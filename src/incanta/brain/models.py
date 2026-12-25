"""Model discovery and the ``llm.model = "auto"`` picker.

Free models come and go every week, so Incanta asks the provider what exists and
picks the best one that supports tool calling:

  * ``openrouter``: public ``/models`` (pricing + supported_parameters). Only
    ``:free`` models (price 0) with ``tools`` support are candidates.
  * ``opencode`` (Zen) / ``opencode-go``: ``/models`` lists cost, capabilities
    and which API each model speaks. We need ``chat-completions`` models.
  * ``ollama``: whatever is pulled locally.

The ranked list is cached in ``cfg.cache_dir/models-<provider>-<role>.json``
for ``llm.auto_cache_hours`` (default 24). The first entry is the model, the
rest become fallbacks when it rate-limits.

CLI: ``incanta models [list|pick|refresh] [--provider P] [--free] [--role R]``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger("incanta.models")

# Where each provider lists its models (OpenAI-style /models unless noted).
MODELS_URL: dict[str, str] = {
    "opencode": "https://opencode.ai/inference/v1/models",
    "opencode-go": "https://opencode.ai/inference/go/v1/models",
    "openrouter": "https://openrouter.ai/api/v1/models",
}

# Used when the /models call fails and nothing is cached. Checked Dec 2026.
STATIC_FALLBACKS: dict[str, list[str]] = {
    "openrouter": [
        "z-ai/glm-5.3:free",
        "nvidia/nemotron-3.5-super-vl:free",
        "google/gemma-4-31b-it:free",
        "nvidia/nemotron-3-ultra-550b-a55b:free",
        "prime-intellect/intellect-4:free",
    ],
    "opencode": [
        "deepseek-v4.1-flash-free",
        "mimo-v2.6-flash-free",
        "nemotron-3.5-super-vl-free",
        "big-pickle",
        "hy4-flash-free",
    ],
    "opencode-go": ["deepseek-v4.1-flash", "glm-5.3-flash", "mimo-v2.6-flash", "kimi-k3"],
    "ollama": ["qwen3:8b", "qwen3:4b", "llama3.1:8b"],
    # Providers without a useful catalogue: tried after the preset default.
    "gemini": ["gemini-3.1-flash-lite", "gemini-flash-lite-latest"],
}

# Families we trust for agentic tool use, best first. Matched as substrings.
PREFERRED = [
    "deepseek-v4", "glm-5", "kimi-k3", "qwen3", "qwen4", "nemotron-3.5-super", "nemotron-3-ultra",
    "mimo-v2", "gemini", "gemma-4-31b", "minimax", "intellect", "gpt-oss", "big-pickle", "llama",
]
# Models that are too small or too special to drive a desktop agent.
AVOID = re.compile(r"(?:^|[-/_:])(?:[0-3](?:\.\d)?b|nano|tiny|mini-?1|embed|guard|toolcall|tts|lfm)", re.I)


@dataclass
class ModelInfo:
    id: str
    name: str = ""
    free: bool = False
    tools: bool = False
    vision: bool = False
    context: int = 0
    chat_api: bool = True       # reachable through /chat/completions
    price: float = 0.0          # prompt price per 1M tokens (0 = free / unknown)

    def label(self) -> str:
        tags = [t for t, on in (("free", self.free), ("tools", self.tools), ("vision", self.vision)) if on]
        ctx = f"{self.context // 1000}k" if self.context else "?"
        return f"{self.id}  [{', '.join(tags)}] ctx={ctx}"


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------


def _headers(provider: str) -> dict[str, str]:
    from incanta.brain.llm import PROVIDERS, client_headers

    preset = PROVIDERS.get(provider)
    headers = dict(client_headers(provider))
    key = os.environ.get(preset.key_env, "") if preset and preset.key_env else ""
    if key:
        headers["Authorization"] = f"Bearer {key}"
    return headers


def _models_url(provider: str) -> str:
    if provider in MODELS_URL:
        return MODELS_URL[provider]
    from incanta.brain.llm import resolve_settings

    return resolve_settings("main", provider=provider).base_url.rstrip("/") + "/models"


def fetch_raw(provider: str, timeout: float = 10.0) -> list[dict[str, Any]]:
    """GET the provider's model list. Raises on network/HTTP errors."""
    import httpx

    resp = httpx.get(_models_url(provider), headers=_headers(provider), timeout=timeout)
    resp.raise_for_status()
    body = resp.json()
    data = body.get("data", body.get("models", [])) if isinstance(body, dict) else body
    return [m for m in data if isinstance(m, dict)]


def _num(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def parse_openrouter(m: dict[str, Any]) -> ModelInfo:
    pricing = m.get("pricing") or {}
    prompt, completion = _num(pricing.get("prompt")), _num(pricing.get("completion"))
    arch = m.get("architecture") or {}
    return ModelInfo(
        id=m.get("id", ""),
        name=m.get("name", ""),
        free=prompt == 0 and completion == 0,
        tools="tools" in (m.get("supported_parameters") or []),
        vision="image" in (arch.get("input_modalities") or []),
        context=int(m.get("context_length") or 0),
        price=prompt * 1e6,
    )


def parse_opencode(m: dict[str, Any]) -> ModelInfo | None:
    if m.get("type", "chat") != "chat":
        return None
    cost = ((m.get("cost") or {}).get("text") or {})
    prompt = _num((cost.get("input") or {}).get("price"))
    completion = _num((cost.get("output") or {}).get("price"))
    inputs = ((m.get("modalities") or {}).get("input")) or []
    caps = m.get("capabilities") or {}
    return ModelInfo(
        id=m.get("id", ""),
        name=m.get("name", ""),
        free=prompt == 0 and completion == 0,
        tools=bool((caps.get("tools") or {}).get("supported")),
        vision=any("image" in str(i) for i in inputs),
        context=int(((m.get("limit") or {}).get("context")) or 0),
        chat_api="chat-completions" in (m.get("api") or {"chat-completions": 1}),
        price=prompt,
    )


def parse_generic(m: dict[str, Any], provider: str) -> ModelInfo:
    mid = str(m.get("id") or m.get("name") or "").removeprefix("models/")
    local = provider in {"ollama", "custom"}
    return ModelInfo(id=mid, name=mid, free=local, tools=True, vision=bool(re.search(r"vl|vision|llava|gemma3|gemma-4", mid)))


def list_models(provider: str, timeout: float = 10.0) -> list[ModelInfo]:
    """List the chat models a provider offers right now."""
    raw = fetch_raw(provider, timeout)
    if provider == "openrouter":
        return [parse_openrouter(m) for m in raw]
    if provider.startswith("opencode"):
        return [i for i in (parse_opencode(m) for m in raw) if i is not None]
    return [parse_generic(m, provider) for m in raw]


# ---------------------------------------------------------------------------
# Ranking + caching
# ---------------------------------------------------------------------------


def _pref_index(model_id: str) -> int:
    low = model_id.lower()
    for i, fam in enumerate(PREFERRED):
        if fam in low:
            return i
    return len(PREFERRED)


def score(m: ModelInfo, role: str = "main") -> float:
    """Higher is better."""
    s = 100.0 - 4 * _pref_index(m.id)
    s += min(m.context, 1_000_000) / 100_000          # up to +10 for long context
    if m.vision:
        s += 30 if role == "vision" else 2
    if role == "fast" and m.price:
        s -= m.price * 5
    if AVOID.search(m.id):
        s -= 60
    if m.id.startswith("~") or "latest" in m.id:
        s -= 3                                          # moving aliases: fine, but prefer pinned
    return s


def rank(models: list[ModelInfo], provider: str, role: str = "main") -> list[str]:
    """Filter to usable candidates and order them best first."""
    pool = [m for m in models if m.tools and m.chat_api and m.id]
    if provider in {"openrouter", "opencode"}:
        pool = [m for m in pool if m.free]
    if role == "vision":
        pool = [m for m in pool if m.vision] or pool
    pool.sort(key=lambda m: score(m, role), reverse=True)
    return [m.id for m in pool]


def _cache_file(provider: str, role: str) -> Path:
    from incanta.config import get_config

    return get_config().cache_dir / f"models-{provider}-{role}.json"


def _read_cache(path: Path, max_age: float) -> list[str] | None:
    try:
        data = json.loads(path.read_text())
        if time.time() - float(data["ts"]) <= max_age and data["models"]:
            return list(data["models"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def candidates(provider: str, role: str = "main", *, refresh: bool = False, limit: int = 6) -> list[str]:
    """Ranked model ids for ``model = "auto"``. Cached; never raises."""
    from incanta.brain.llm import AUTO, PROVIDERS
    from incanta.config import get_config

    preset = PROVIDERS.get(provider)
    if provider not in MODELS_URL and provider != "ollama":
        # No useful catalogue (e.g. gemini, openai): use the preset's model.
        model = {"vision": preset.default_vision_model, "fast": preset.default_fast_model}.get(role, preset.default_model) if preset else ""
        ids = [model] if model and model != AUTO else []
        return [*ids, *(m for m in STATIC_FALLBACKS.get(provider, []) if m not in ids)][:limit]
    hours = float(get_config().get("llm.auto_cache_hours", 24))
    path = _cache_file(provider, role)
    if not refresh and provider != "ollama":  # local list is cheap and changes often
        cached = _read_cache(path, hours * 3600)
        if cached:
            return cached[:limit]
    try:
        ranked = rank(list_models(provider, timeout=2.0 if provider == "ollama" else 8.0), provider, role)
    except Exception as e:  # noqa: BLE001 - offline, bad key, provider down
        log.info("model list for %s unavailable (%s); using fallbacks", provider, e)
        ranked = []
    if ranked:
        try:
            path.write_text(json.dumps({"ts": time.time(), "provider": provider, "models": ranked[:20]}))
        except OSError:
            pass
        return ranked[:limit]
    stale = _read_cache(path, float("inf"))
    return (stale or STATIC_FALLBACKS.get(provider, []))[:limit]


def pick_model(provider: str, role: str = "main", *, refresh: bool = False) -> str:
    """The single best model for ``provider``/``role`` ("" if unknown)."""
    found = candidates(provider, role, refresh=refresh, limit=1)
    return found[0] if found else ""


def model_info(provider: str, model: str) -> ModelInfo | None:
    """Metadata for one model, from cache-friendly listing. None if unknown."""
    try:
        for m in list_models(provider, timeout=5.0):
            if m.id == model:
                return m
    except Exception:  # noqa: BLE001
        return None
    return None


# ---------------------------------------------------------------------------
# CLI: incanta models
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    import argparse

    from rich.console import Console

    from incanta.brain.llm import resolve_settings

    p = argparse.ArgumentParser(prog="incanta models", description="List or pick LLM models.")
    p.add_argument("action", nargs="?", default="list", choices=["list", "pick", "refresh"])
    p.add_argument("--provider", default=None, help="provider preset (default: the configured one)")
    p.add_argument("--role", default="main", choices=["main", "vision", "fast"])
    p.add_argument("--free", action="store_true", help="only free models")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    args = p.parse_args(argv or [])

    console = Console()
    provider = args.provider or resolve_settings(args.role).provider
    if args.action in {"pick", "refresh"}:
        ranked = candidates(provider, args.role, refresh=True)
        if args.json:
            print(json.dumps({"provider": provider, "role": args.role, "models": ranked}))
        elif ranked:
            console.print(f"[bold]{provider}[/] {args.role}: [green]{ranked[0]}[/]")
            for alt in ranked[1:]:
                console.print(f"  fallback: {alt}")
        else:
            console.print(f"No usable models found for {provider}.")
        return 0 if ranked else 1
    try:
        models = list_models(provider)
    except Exception as e:  # noqa: BLE001
        console.print(f"[red]Could not list models for {provider}:[/] {e}")
        return 1
    if args.free:
        models = [m for m in models if m.free]
    if args.json:
        print(json.dumps([asdict(m) for m in models]))
        return 0
    best = set(rank(models, provider, args.role)[:1])
    for m in sorted(models, key=lambda m: (not m.free, m.id)):
        mark = "[green]*[/] " if m.id in best else "  "
        console.print(mark + m.label(), highlight=False)
    console.print(f"\n{len(models)} models. * = what model=\"auto\" picks. Set it with [bold]llm.model[/] in config.toml.")
    return 0


_VISION_HINT = re.compile(
    r"gemini|gpt-4|gpt-5|gpt-6|claude|gemma-?[34]|-vl|vl[:\-]|vision|llava|pixtral|llama-4|kimi-k3|minimax-m3|deepseek-?v4\.1|glm-?5\.3-flash|omni|qwen2\.5vl|qwen3-vl",
    re.I,
)
_VISION_CACHE: dict[tuple[str, str], bool] = {}


def supports_vision(provider: str, model: str) -> bool:
    """Best guess whether ``model`` accepts images. Config ``llm.vision_input`` overrides."""
    from incanta.config import get_config

    forced = get_config().get("llm.vision_input", "auto")
    if isinstance(forced, bool):
        return forced
    key = (provider, model)
    if key not in _VISION_CACHE:
        info = model_info(provider, model) if provider in MODELS_URL else None
        _VISION_CACHE[key] = info.vision if info else bool(_VISION_HINT.search(model))
    return _VISION_CACHE[key]
