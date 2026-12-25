"""LLM access through any OpenAI-compatible endpoint, free models first.

One client covers: OpenCode Zen / Go, OpenRouter, Ollama, llama.cpp server,
LM Studio, vLLM (local) and OpenAI, Gemini, Anthropic, Groq, DeepSeek, Mistral, Sarvam.

Config:
    [llm]
    provider = "auto"        # auto | opencode | opencode-go | openrouter | gemini | ollama | openai | anthropic | groq | sarvam | custom
    model = "auto"           # "auto" = best free tool-calling model (see incanta.brain.models); "" = preset default
    base_url = ""            # only for custom / overriding
    api_key_env = ""         # env var holding the key (default per provider)
    temperature = 0.3
    fallbacks = []           # tried in order on 429/errors: "model-id" (same provider) or "provider:model-id"
    auto_fallbacks = true    # after a pinned model, try the provider's ranked list
    cross_provider_fallback = true  # then the best model of every other provider you have a key for
    offline_fallback = true  # finally try local Ollama
    max_retry_wait = 4.0     # seconds we will sleep for a 429 Retry-After before moving on
    timeout = 25.0           # per request; a stuck model falls back sooner

    [llm.vision]             # model used for screenshots; inherits [llm] keys
    model = ""

    [llm.fast]               # cheap model for routing/summaries; inherits [llm] keys
    model = ""

Usage:
    llm = get_llm()                       # role "main"
    resp = await llm.chat(messages, tools=REGISTRY.openai_schemas())
    async for chunk in llm.stream(messages, tools=...): ...
    async for text in llm.stream_text(messages, stats=stats): ...   # plain text deltas
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Any, AsyncIterator

from incanta.config import get_config

log = logging.getLogger("incanta.llm")

AUTO = "auto"
SESSION_ID = uuid.uuid4().hex


@dataclass(frozen=True)
class Provider:
    name: str
    base_url: str
    key_env: str | None
    default_model: str
    default_vision_model: str
    default_fast_model: str


PROVIDERS: dict[str, Provider] = {
    # Free tiers first. "auto" models are discovered from the provider's /models
    # list (incanta.brain.models): free + tool calling + chat-completions API.
    "opencode": Provider("opencode", "https://opencode.ai/inference/openai/v1", "OPENCODE_API_KEY", AUTO, AUTO, AUTO),
    "opencode-go": Provider("opencode-go", "https://opencode.ai/inference/go/openai/v1", "OPENCODE_API_KEY", AUTO, AUTO, AUTO),
    "openrouter": Provider("openrouter", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", AUTO, AUTO, AUTO),
    "gemini": Provider("gemini", "https://generativelanguage.googleapis.com/v1beta/openai/", "GOOGLE_API_KEY", "gemini-flash-lite-latest", "gemini-flash-lite-latest", "gemini-flash-lite-latest"),
    "groq": Provider("groq", "https://api.groq.com/openai/v1", "GROQ_API_KEY", "openai/gpt-oss-120b", "meta-llama/llama-4-scout-17b-16e-instruct", "llama-3.1-8b-instant"),
    "ollama": Provider("ollama", "http://localhost:11434/v1", None, "qwen3:8b", "qwen2.5vl:7b", "qwen3:4b"),
    "openai": Provider("openai", "https://api.openai.com/v1", "OPENAI_API_KEY", "gpt-4.1-mini", "gpt-4.1-mini", "gpt-4.1-nano"),
    "anthropic": Provider("anthropic", "https://api.anthropic.com/v1/", "ANTHROPIC_API_KEY", "claude-haiku-4-5", "claude-haiku-4-5", "claude-haiku-4-5"),
    "deepseek": Provider("deepseek", "https://api.deepseek.com/v1", "DEEPSEEK_API_KEY", "deepseek-chat", "deepseek-chat", "deepseek-chat"),
    "mistral": Provider("mistral", "https://api.mistral.ai/v1", "MISTRAL_API_KEY", "mistral-medium-latest", "pixtral-large-latest", "mistral-small-latest"),
    "sarvam": Provider("sarvam", "https://api.sarvam.ai/v2", "SARVAM_API_KEY", "sarvam-105b", "gemma4", "sarvam-105b-conversations"),
}

# Order used by provider = "auto": first one whose key is present wins, else ollama.
AUTO_ORDER = ["openrouter", "groq", "gemini", "opencode-go", "opencode", "anthropic", "openai", "deepseek", "mistral", "sarvam"]


def detect_provider() -> str:
    for name in AUTO_ORDER:
        env = PROVIDERS[name].key_env
        if env and os.environ.get(env):
            return name
    return "ollama"


def client_headers(provider: str) -> dict[str, str]:
    """Extra HTTP headers some providers want (attribution, session ids)."""
    from incanta import __version__

    if provider.startswith("opencode"):
        # OpenCode Go requires a client User-Agent and a stable session header.
        return {"User-Agent": f"incanta/{__version__}", "x-opencode-session": SESSION_ID}
    if provider == "openrouter":
        return {"HTTP-Referer": "https://github.com/Aerex0/Incanta", "X-Title": "Incanta"}
    return {}


@dataclass
class LLMSettings:
    provider: str
    model: str
    base_url: str
    api_key: str
    temperature: float
    role: str
    fallbacks: list[str] = field(default_factory=list)
    offline_fallback: bool = True
    auto_fallbacks: bool = True
    cross_provider_fallback: bool = True
    reasoning_effort: str = ""  # "" = the model's default; "low" keeps thinking models quick
    max_retry_wait: float = 4.0
    timeout: float = 25.0


def resolve_settings(role: str = "main", provider: str | None = None) -> LLMSettings:
    cfg = get_config()
    base = cfg.section("llm")
    over = cfg.section(f"llm.{role}") if role != "main" else {}
    merged = {**{k: v for k, v in base.items() if not isinstance(v, dict)}, **over}
    if provider:
        merged = {k: v for k, v in merged.items() if k not in {"model", "base_url", "api_key_env"}}
        merged["provider"] = provider

    provider = merged.get("provider", "auto") or "auto"
    if provider == "auto":
        provider = detect_provider()
    preset = PROVIDERS.get(provider)

    model = str(merged.get("model") or "")
    if not model and preset:
        model = {"vision": preset.default_vision_model, "fast": preset.default_fast_model}.get(role, preset.default_model)
    base_url = merged.get("base_url") or (preset.base_url if preset else "")
    key_env = merged.get("api_key_env") or (preset.key_env if preset else None)
    api_key = (os.environ.get(key_env, "") if key_env else "") or "not-needed"
    fallbacks = merged.get("fallbacks") or []
    if isinstance(fallbacks, str):
        fallbacks = [f.strip() for f in fallbacks.split(",") if f.strip()]
    return LLMSettings(
        provider=provider,
        model=model,
        base_url=base_url,
        api_key=api_key,
        temperature=float(merged.get("temperature", 0.3)),
        role=role,
        fallbacks=list(fallbacks),
        offline_fallback=bool(merged.get("offline_fallback", True)),
        auto_fallbacks=bool(merged.get("auto_fallbacks", True)),
        cross_provider_fallback=bool(merged.get("cross_provider_fallback", True)),
        reasoning_effort=str(merged.get("reasoning_effort", "") or ""),
        max_retry_wait=float(merged.get("max_retry_wait", 4.0)),
        timeout=float(merged.get("timeout", 25.0)),
    )


# ---------------------------------------------------------------------------
# Targets: (provider, model) pairs tried in order
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Target:
    provider: str
    model: str
    base_url: str
    api_key: str

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.model}"


def split_fallback(entry: str, default_provider: str) -> tuple[str, str]:
    """``"ollama:qwen3:8b"`` → (ollama, qwen3:8b); ``"z-ai/glm-5.3:free"`` → (default, same)."""
    head, sep, rest = entry.partition(":")
    if sep and head in PROVIDERS and rest:
        return head, rest
    return default_provider, entry


def _expand(provider: str, model: str, s: LLMSettings, models_fn: Any) -> list[Target]:
    if provider == s.provider:
        base_url, api_key = s.base_url, s.api_key
    else:
        other = resolve_settings(s.role, provider=provider)
        base_url, api_key = other.base_url, other.api_key
    if model in {AUTO, ""}:
        ids = models_fn(provider, s.role) or []
    else:
        ids = [model]
    return [Target(provider, m, base_url, api_key) for m in ids]


def build_targets(s: LLMSettings, models_fn: Any) -> list[Target]:
    """Primary model (or the ranked auto list), then fallbacks, then Ollama."""
    out: list[Target] = []
    out += _expand(s.provider, s.model or AUTO, s, models_fn)
    for entry in s.fallbacks:
        prov, model = split_fallback(str(entry), s.provider)
        out += _expand(prov, model, s, models_fn)
    if s.auto_fallbacks and s.model not in {AUTO, ""}:
        out += _expand(s.provider, AUTO, s, models_fn)   # same provider's ranked list
    if s.cross_provider_fallback:
        # Other providers the user has a key for: their best model each, in AUTO_ORDER.
        for prov in AUTO_ORDER:
            env = PROVIDERS[prov].key_env
            if prov != s.provider and env and os.environ.get(env):
                out += _expand(prov, AUTO, s, models_fn)[:2]
    if s.offline_fallback and s.provider != "ollama":
        out += _expand("ollama", AUTO, s, models_fn)[:1]
    seen: set[str] = set()
    unique = []
    for t in out:
        if t.key not in seen:
            seen.add(t.key)
            unique.append(t)
    return unique


def _default_models_fn(provider: str, role: str) -> list[str]:
    from incanta.brain.models import candidates

    return candidates(provider, role)


def _blocks_path() -> Any:
    from incanta.config import get_config

    return get_config().cache_dir / "llm_blocked.json"


def _load_blocks() -> dict[str, float]:
    """Quota refusals survive restarts (e.g. one-shot `incanta do`). Stored as wall-clock expiry."""
    import json

    try:
        raw = json.loads(_blocks_path().read_text())
    except Exception:  # noqa: BLE001
        return {}
    now_wall, now_mono = time.time(), time.monotonic()
    return {k: now_mono + (until - now_wall) for k, until in raw.items() if until > now_wall}


def _save_block(key: str, seconds: float) -> None:
    import json

    try:
        path = _blocks_path()
        raw = json.loads(path.read_text()) if path.exists() else {}
        now = time.time()
        raw = {k: v for k, v in raw.items() if v > now}
        raw[key] = now + seconds
        path.write_text(json.dumps(raw))
    except Exception:  # noqa: BLE001
        log.debug("could not persist model block", exc_info=True)


class AllModelsFailed(RuntimeError):
    """Every target failed; ``errors`` holds (target key, message) pairs."""

    def __init__(self, errors: list[tuple[str, str]]) -> None:
        self.errors = errors
        detail = "; ".join(f"{k}: {m}" for k, m in errors[-4:])
        super().__init__(f"all models failed ({len(errors)} tried): {detail}")


def _retry_after(exc: Exception) -> float | None:
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None) or {}
    for name in ("retry-after", "x-ratelimit-reset-after"):
        val = headers.get(name) if hasattr(headers, "get") else None
        if val:
            try:
                return float(val)
            except ValueError:
                return None
    return None


def _status(exc: Exception) -> int | None:
    return getattr(exc, "status_code", None)


def _short(exc: Exception) -> str:
    msg = str(exc).replace("\n", " ")
    return f"{type(exc).__name__}: {msg[:200]}"


class LLMClient:
    """OpenAI-compatible client with model fallback and 429 backoff."""

    COOLDOWN_429 = 60.0
    COOLDOWN_ERR = 300.0

    def __init__(self, settings: LLMSettings, models_fn: Any = None) -> None:
        self.settings = settings
        self._models_fn = models_fn or _default_models_fn
        self._targets: list[Target] | None = None
        self._clients: dict[tuple[str, str], Any] = {}
        self._cooldown: dict[str, float] = _load_blocks()
        self.current: Target | None = None
        # Kept for callers that want the raw SDK client of the primary endpoint.
        self.client = self._client_for(Target(settings.provider, settings.model, settings.base_url, settings.api_key))

    # -- plumbing -----------------------------------------------------------
    def _client_for(self, t: Target) -> Any:
        key = (t.base_url, t.api_key)
        if key not in self._clients:
            from openai import AsyncOpenAI

            self._clients[key] = AsyncOpenAI(
                base_url=t.base_url,
                api_key=t.api_key,
                timeout=self.settings.timeout,
                max_retries=0,  # we handle retries and fallbacks ourselves
                default_headers=client_headers(t.provider) or None,
            )
        return self._clients[key]

    @property
    def model(self) -> str:
        if self.current:
            return self.current.model
        if self._targets:
            return self._targets[0].model
        return self.settings.model

    @property
    def provider(self) -> str:
        return self.current.provider if self.current else self.settings.provider

    async def targets(self) -> list[Target]:
        """Resolve ``auto`` models (may hit the network once a day)."""
        if self._targets is None:
            targets = await asyncio.to_thread(build_targets, self.settings, self._models_fn)
            if not targets:
                targets = [Target(self.settings.provider, self.settings.model, self.settings.base_url, self.settings.api_key)]
            self._targets = targets
            log.info("LLM %s targets: %s", self.settings.role, ", ".join(t.key for t in targets))
        return self._targets

    def _ordered(self, targets: list[Target]) -> list[Target]:
        now = time.monotonic()
        ready = [t for t in targets if self._cooldown.get(t.key, 0) <= now]
        cooling = sorted((t for t in targets if t not in ready), key=lambda t: self._cooldown[t.key])
        return ready + cooling

    def _params(self, t: Target, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, kw: dict[str, Any]) -> dict[str, Any]:
        kw = dict(kw)
        params: dict[str, Any] = {
            "model": t.model,
            "messages": messages,
            "temperature": kw.pop("temperature", self.settings.temperature),
        }
        if tools:
            params["tools"] = tools
            params["tool_choice"] = kw.pop("tool_choice", "auto")
        else:
            kw.pop("tool_choice", None)
        if self.settings.reasoning_effort:
            params["reasoning_effort"] = self.settings.reasoning_effort
        params.update(kw)
        return params

    async def _create(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, kw: dict[str, Any],
                      skip: set[str] | None = None) -> Any:
        """Call chat.completions.create on each target until one works."""
        import openai

        errors: list[tuple[str, str]] = []
        ordered = [t for t in self._ordered(await self.targets()) if not skip or t.key not in skip]
        for i, t in enumerate(ordered):
            last = i == len(ordered) - 1
            for attempt in range(2):
                try:
                    resp = await self._client_for(t).chat.completions.create(**self._params(t, messages, tools, kw))
                    self.current = t
                    return resp
                except openai.RateLimitError as e:
                    wait = _retry_after(e)
                    errors.append((t.key, _short(e)))
                    if attempt == 0 and (last or (wait is not None and wait <= 1.5)):
                        delay = min(wait if wait is not None else 2.0, self.settings.max_retry_wait)
                        log.info("%s rate-limited; retrying in %.1fs", t.key, delay)
                        await asyncio.sleep(delay)
                        continue
                    if "FreeUsageLimit" in str(e) or "subscribe" in str(e).lower():
                        # Quota/plan refusal, not a short burst: skip this model for hours.
                        self._cooldown[t.key] = time.monotonic() + 6 * 3600
                        _save_block(t.key, 6 * 3600)
                        log.info("%s refused (free quota or plan); falling back", t.key)
                        break
                    cool = max(wait or 0, self.COOLDOWN_429)
                    self._cooldown[t.key] = time.monotonic() + cool
                    _save_block(t.key, cool)  # so one-shot `incanta do` runs skip it too
                    log.info("%s rate-limited; falling back", t.key)
                except (openai.APIConnectionError, openai.APITimeoutError) as e:
                    errors.append((t.key, _short(e)))
                    self._cooldown[t.key] = time.monotonic() + 120
                except openai.APIStatusError as e:
                    errors.append((t.key, _short(e)))
                    status = _status(e) or 0
                    if status == 400 and not _model_problem(e):
                        raise  # our request is bad; another model will not fix it
                    self._cooldown[t.key] = time.monotonic() + (self.COOLDOWN_ERR if status in {401, 402, 403, 404} else 30)
                    log.info("%s failed (%s); falling back", t.key, status)
                break
        raise AllModelsFailed(errors)

    # -- public API ---------------------------------------------------------
    async def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None, **kw: Any) -> Any:
        """Non-streaming completion. Returns the OpenAI ``ChatCompletion``."""
        return await self._create(messages, tools, kw)

    async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None, **kw: Any) -> AsyncIterator[Any]:
        """Streaming completion. Yields raw ``ChatCompletionChunk`` objects.

        Falls back to the next model only before the first chunk arrives.
        """
        resp = await self._create(messages, tools, {**kw, "stream": True})
        async for chunk in resp:
            yield chunk

    async def stream_text(self, messages: list[dict[str, Any]], *, stats: "StreamStats | None" = None,
                          **kw: Any) -> AsyncIterator[str]:
        """Stream plain text deltas (no tools), for replies parsed as they arrive.

        Falls back to the next model when a target fails before its first
        token, including a stream that opens fine and then dies or stays
        empty. Once text has been yielded the caller may already have acted on
        it, so a later failure is raised instead of silently starting over.
        ``stats`` records which model answered and the time to first token.
        """
        stats = stats if stats is not None else StreamStats()
        stats.started = time.monotonic()
        skip: set[str] = set()
        while True:
            resp = await self._create(messages, None, {**kw, "stream": True}, skip=skip)
            target = self.current
            stats.target = target.key if target else ""
            got_text = False
            try:
                async for chunk in resp:
                    text = _delta_text(chunk)
                    if not text:
                        continue
                    if not got_text:
                        got_text = True
                        stats.first_token_at = time.monotonic()
                    stats.chars += len(text)
                    yield text
            except Exception as e:  # noqa: BLE001 - fallback only before the first token
                if got_text or target is None or isinstance(e, asyncio.CancelledError):
                    raise
                log.info("%s failed before its first token (%s); falling back", target.key, _short(e))
                self._cooldown[target.key] = time.monotonic() + 30
                skip.add(target.key)
                stats.fallbacks += 1
                continue
            if got_text or target is None:
                return
            log.info("%s sent an empty reply; trying the next model", target.key)
            skip.add(target.key)
            stats.fallbacks += 1

    async def complete(self, prompt: str, system: str | None = None, **kw: Any) -> str:
        """Convenience: one prompt in, text out."""
        msgs: list[dict[str, Any]] = []
        if system:
            msgs.append({"role": "system", "content": system})
        msgs.append({"role": "user", "content": prompt})
        resp = await self.chat(msgs, **kw)
        return (resp.choices[0].message.content or "").strip()

    def with_model(self, model: str) -> "LLMClient":
        """A sibling client pinned to another model on the same provider."""
        return LLMClient(replace(self.settings, model=model, fallbacks=[], auto_fallbacks=False,
                                 offline_fallback=False, cross_provider_fallback=False), self._models_fn)


@dataclass
class StreamStats:
    """Timing of one streamed reply (monotonic seconds)."""

    target: str = ""
    started: float = 0.0
    first_token_at: float | None = None
    chars: int = 0
    fallbacks: int = 0

    @property
    def ttft_ms(self) -> float | None:
        """Time to first token, or None if no text arrived."""
        if self.first_token_at is None:
            return None
        return round((self.first_token_at - self.started) * 1000, 1)


def _delta_text(chunk: Any) -> str:
    """The visible text of one stream chunk ("" for role, tool or usage chunks)."""
    choices = getattr(chunk, "choices", None)
    if not choices:
        return ""
    delta = getattr(choices[0], "delta", None)
    return (getattr(delta, "content", None) or "") if delta is not None else ""


def _model_problem(exc: Exception) -> bool:
    """True if a 400 looks model-specific (unsupported tools/images, unknown model)."""
    text = str(exc).lower()
    return any(w in text for w in ("model", "tool", "function", "image", "not support", "unsupported", "provider"))


@lru_cache(maxsize=8)
def get_llm(role: str = "main") -> LLMClient:
    return LLMClient(resolve_settings(role))
