from types import SimpleNamespace

import httpx
import openai
import pytest

from incanta.brain.llm import (
    PROVIDERS,
    AllModelsFailed,
    LLMClient,
    LLMSettings,
    Target,
    build_targets,
    split_fallback,
)


def settings(**kw):
    base = dict(provider="openrouter", model="auto", base_url="http://x", api_key="k", temperature=0.3, role="main",
                fallbacks=[], offline_fallback=False, cross_provider_fallback=False, max_retry_wait=0.01)
    base.update(kw)
    return LLMSettings(**base)


def err(cls, status, headers=None):
    resp = httpx.Response(status, request=httpx.Request("POST", "http://x"), headers=headers or {})
    return cls(f"error {status}", response=resp, body=None)


class FakeCompletions:
    def __init__(self, behaviour):
        self.behaviour = behaviour  # model -> list of exceptions/results to return in order
        self.calls = []

    async def create(self, **params):
        self.calls.append(params["model"])
        queue = self.behaviour[params["model"]]
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return item


def client_with(behaviour, **kw):
    llm = LLMClient(settings(**kw), models_fn=lambda p, r: ["a:free", "b:free", "c:free"])
    comps = FakeCompletions(behaviour)
    llm._client_for = lambda t: SimpleNamespace(chat=SimpleNamespace(completions=comps))
    return llm, comps


async def test_429_falls_back_to_next_model():
    ok = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="hi"))])
    llm, comps = client_with({"a:free": [err(openai.RateLimitError, 429)], "b:free": [ok], "c:free": [ok]})
    assert await llm.complete("hello") == "hi"
    assert comps.calls == ["a:free", "b:free"]
    assert llm.model == "b:free"
    # a:free is cooling down, so the next call goes straight to b
    comps.calls.clear()
    await llm.complete("again")
    assert comps.calls == ["b:free"]


async def test_429_short_retry_after_retries_same_model():
    ok = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="hi"))])
    llm, comps = client_with({"a:free": [err(openai.RateLimitError, 429, {"retry-after": "0.01"}), ok], "b:free": [ok], "c:free": [ok]})
    await llm.complete("x")
    assert comps.calls == ["a:free", "a:free"]


async def test_all_fail_raises_with_details():
    e = err(openai.InternalServerError, 503)
    llm, _ = client_with({"a:free": [e], "b:free": [e], "c:free": [err(openai.NotFoundError, 404)]})
    with pytest.raises(AllModelsFailed) as info:
        await llm.complete("x")
    assert len(info.value.errors) == 3


async def test_plain_400_is_not_retried():
    llm, comps = client_with({"a:free": [err(openai.BadRequestError, 400)], "b:free": [None], "c:free": [None]})
    with pytest.raises(openai.BadRequestError):
        await llm.complete("x")
    assert comps.calls == ["a:free"]


def test_split_fallback():
    assert split_fallback("ollama:qwen3:8b", "openrouter") == ("ollama", "qwen3:8b")
    assert split_fallback("z-ai/glm-5.3:free", "openrouter") == ("openrouter", "z-ai/glm-5.3:free")


def test_build_targets_orders_and_dedupes():
    s = settings(model="m1", fallbacks=["m2", "m1", "gemini:gemini-flash-latest"])
    keys = [t.key for t in build_targets(s, lambda p, r: ["m3"])]
    assert keys == ["openrouter:m1", "openrouter:m2", "gemini:gemini-flash-latest", "openrouter:m3"]


def test_sarvam_preset_uses_a_vision_model_for_screenshots():
    preset = PROVIDERS["sarvam"]
    assert preset.base_url == "https://api.sarvam.ai/v2"
    assert preset.key_env == "SARVAM_API_KEY"
    assert preset.default_model == "sarvam-105b"
    assert preset.default_vision_model == "gemma4"


def test_cross_provider_fallback_uses_other_keys(monkeypatch):
    for env in ("OPENCODE_API_KEY", "OPENROUTER_API_KEY", "GOOGLE_API_KEY", "GROQ_API_KEY", "ANTHROPIC_API_KEY",
                "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "MISTRAL_API_KEY", "SARVAM_API_KEY"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "g")
    s = settings(provider="opencode", cross_provider_fallback=True)
    keys = [t.key for t in build_targets(s, lambda p, r: [f"{p}-best", f"{p}-2nd", f"{p}-3rd"])]
    assert keys == ["opencode:opencode-best", "opencode:opencode-2nd", "opencode:opencode-3rd",
                    "gemini:gemini-best", "gemini:gemini-2nd"]


def test_quota_refusal_is_remembered(tmp_path, monkeypatch):
    from incanta.brain import llm as L

    monkeypatch.setattr(L, "_blocks_path", lambda: tmp_path / "blocked.json")
    L._save_block("opencode:free-model", 3600)
    blocks = L._load_blocks()
    assert "opencode:free-model" in blocks


# -- streamed text -------------------------------------------------------------


def _text_chunk(text):
    return SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=text))])


class FakeStream:
    def __init__(self, parts, fail_after=None):
        self.parts, self.fail_after = parts, fail_after

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for i, p in enumerate(self.parts):
            if self.fail_after is not None and i == self.fail_after:
                raise openai.APIConnectionError(request=httpx.Request("POST", "http://x"))
            yield _text_chunk(p) if p is not None else SimpleNamespace(choices=[])


async def test_stream_text_yields_deltas_and_measures_ttft():
    from incanta.brain.llm import StreamStats

    llm, comps = client_with({"a:free": [FakeStream([None, "click 1 2\n", "done"])], "b:free": [None], "c:free": [None]})
    stats = StreamStats()
    out = [t async for t in llm.stream_text([{"role": "user", "content": "x"}], stats=stats)]
    assert out == ["click 1 2\n", "done"]
    assert stats.target == "openrouter:a:free" and stats.chars == 14
    assert stats.ttft_ms is not None and stats.ttft_ms >= 0


async def test_stream_text_falls_back_before_the_first_token():
    from incanta.brain.llm import StreamStats

    llm, comps = client_with({
        "a:free": [FakeStream(["x"], fail_after=0)],     # dies before any text
        "b:free": [FakeStream([None, None])],            # opens but says nothing
        "c:free": [FakeStream(["ok"])],
    })
    stats = StreamStats()
    out = [t async for t in llm.stream_text([{"role": "user", "content": "x"}], stats=stats)]
    assert out == ["ok"]
    assert comps.calls == ["a:free", "b:free", "c:free"]
    assert stats.fallbacks == 2 and stats.target.endswith("c:free")


async def test_stream_text_does_not_restart_after_text_was_sent():
    llm, comps = client_with({"a:free": [FakeStream(["click 1 2\n", "more"], fail_after=1)], "b:free": [FakeStream(["no"])], "c:free": [None]})
    got = []
    with pytest.raises(openai.APIConnectionError):
        async for t in llm.stream_text([{"role": "user", "content": "x"}]):
            got.append(t)
    assert got == ["click 1 2\n"]
    assert comps.calls == ["a:free"]


def test_reasoning_effort_is_sent_only_when_set():
    target = Target("gemini", "gemini-flash-lite-latest", "", "")
    quick = LLMClient(settings(reasoning_effort="low"), models_fn=lambda p, r: [])
    default = LLMClient(settings(), models_fn=lambda p, r: [])
    assert quick._params(target, [], None, {})["reasoning_effort"] == "low"
    assert "reasoning_effort" not in default._params(target, [], None, {})
