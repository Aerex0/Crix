"""Model access through Sarvam's OpenAI-compatible API.

Config:
    [llm]
    model = ""               # "" = sarvam-105b
    temperature = 0.3
    reasoning_effort = "low" # "" = the model's default
    fallbacks = ["deepseekv4.1-flash-1214"]   # tried in order on 429s and errors
    max_retry_wait = 4.0     # seconds we will sleep for a 429 Retry-After before moving on
    timeout = 25.0           # per request; a stuck model falls back sooner

    [llm.vision]             # model used for screenshots; inherits [llm] keys
    model = ""               # "" = glm5.3-flash

    [llm.fast]               # quick model for routing and summaries; inherits [llm] keys
    model = ""               # "" = sarvam-105b-conversations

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
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Any, AsyncIterator

from incanta.config import get_config

log = logging.getLogger("incanta.llm")

PROVIDER = "sarvam"
BASE_URL = "https://api.sarvam.ai/v2"
KEY_ENV = "SARVAM_API_KEY"
DEFAULT_MODELS = {"main": "sarvam-105b", "vision": "glm5.3-flash", "fast": "sarvam-105b-conversations"}
DEFAULT_FALLBACKS = ["deepseekv4.1-flash-1214"]


@dataclass
class LLMSettings:
    provider: str
    model: str
    base_url: str
    api_key: str
    temperature: float
    role: str
    fallbacks: list[str] = field(default_factory=list)
    reasoning_effort: str = ""  # "" = the model's default; "low" keeps thinking models quick
    max_retry_wait: float = 4.0
    timeout: float = 25.0


def resolve_settings(role: str = "main") -> LLMSettings:
    cfg = get_config()
    base = cfg.section("llm")
    over = cfg.section(f"llm.{role}") if role != "main" else {}
    merged = {**{k: v for k, v in base.items() if not isinstance(v, dict)}, **over}

    model = str(merged.get("model") or "")
    if model in {"", "auto"}:
        model = DEFAULT_MODELS.get(role, DEFAULT_MODELS["main"])
    fallbacks = merged.get("fallbacks", DEFAULT_FALLBACKS)
    if isinstance(fallbacks, str):
        fallbacks = [f.strip() for f in fallbacks.split(",") if f.strip()]
    return LLMSettings(
        provider=PROVIDER,
        model=model,
        base_url=str(merged.get("base_url") or BASE_URL),
        api_key=os.environ.get(KEY_ENV, "") or "missing",
        temperature=float(merged.get("temperature", 0.3)),
        role=role,
        fallbacks=[str(f) for f in fallbacks],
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


def build_targets(s: LLMSettings) -> list[Target]:
    """The configured model, then its fallbacks, without duplicates."""
    out: list[Target] = []
    for model in [s.model, *s.fallbacks]:
        target = Target(s.provider, model, s.base_url, s.api_key)
        if model and target not in out:
            out.append(target)
    return out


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

    def __init__(self, settings: LLMSettings) -> None:
        self.settings = settings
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
        if self._targets is None:
            targets = build_targets(self.settings)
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
        """A sibling client pinned to another model."""
        return LLMClient(replace(self.settings, model=model, fallbacks=[]))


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
