from types import SimpleNamespace

import httpx
import openai
import pytest

from incanta.brain.llm import (
    AllModelsFailed,
    LLMClient,
    LLMSettings,
    Target,
    build_targets,
    resolve_settings,
)


def settings(**kw):
    base = dict(provider="sarvam", model="a", base_url="http://x", api_key="k", temperature=0.3, role="main",
                fallbacks=["b", "c"], max_retry_wait=0.01)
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
    llm = LLMClient(settings(**kw))
    comps = FakeCompletions(behaviour)
    llm._client_for = lambda t: SimpleNamespace(chat=SimpleNamespace(completions=comps))
    return llm, comps


async def test_429_falls_back_to_next_model():
    ok = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="hi"))])
    llm, comps = client_with({"a": [err(openai.RateLimitError, 429)], "b": [ok], "c": [ok]})
    assert await llm.complete("hello") == "hi"
    assert comps.calls == ["a", "b"]
    assert llm.model == "b"
    # a is cooling down, so the next call goes straight to b
    comps.calls.clear()
    await llm.complete("again")
    assert comps.calls == ["b"]


async def test_429_short_retry_after_retries_same_model():
    ok = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="hi"))])
    llm, comps = client_with({"a": [err(openai.RateLimitError, 429, {"retry-after": "0.01"}), ok], "b": [ok], "c": [ok]})
    await llm.complete("x")
    assert comps.calls == ["a", "a"]


async def test_all_fail_raises_with_details():
    e = err(openai.InternalServerError, 503)
    llm, _ = client_with({"a": [e], "b": [e], "c": [err(openai.NotFoundError, 404)]})
    with pytest.raises(AllModelsFailed) as info:
        await llm.complete("x")
    assert len(info.value.errors) == 3


async def test_plain_400_is_not_retried():
    llm, comps = client_with({"a": [err(openai.BadRequestError, 400)], "b": [None], "c": [None]})
    with pytest.raises(openai.BadRequestError):
        await llm.complete("x")
    assert comps.calls == ["a"]


def test_build_targets_orders_and_dedupes():
    s = settings(model="m1", fallbacks=["m2", "m1", "m3"])
    assert [t.key for t in build_targets(s)] == ["sarvam:m1", "sarvam:m2", "sarvam:m3"]


def test_defaults_are_the_sarvam_models(monkeypatch):
    monkeypatch.setenv("SARVAM_API_KEY", "k")
    main, vision, fast = resolve_settings("main"), resolve_settings("vision"), resolve_settings("fast")
    assert main.base_url == "https://api.sarvam.ai/v2" and main.api_key == "k"
    assert (main.model, vision.model, fast.model) == ("sarvam-105b", "glm5.3-flash", "sarvam-105b-conversations")
    assert main.fallbacks == ["deepseekv4.1-flash-1214"]


def test_quota_refusal_is_remembered(tmp_path, monkeypatch):
    from incanta.brain import llm as L

    monkeypatch.setattr(L, "_blocks_path", lambda: tmp_path / "blocked.json")
    L._save_block("sarvam:sarvam-105b", 3600)
    assert "sarvam:sarvam-105b" in L._load_blocks()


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

    llm, comps = client_with({"a": [FakeStream([None, "click 1 2\n", "done"])], "b": [None], "c": [None]})
    stats = StreamStats()
    out = [t async for t in llm.stream_text([{"role": "user", "content": "x"}], stats=stats)]
    assert out == ["click 1 2\n", "done"]
    assert stats.target == "sarvam:a" and stats.chars == 14
    assert stats.ttft_ms is not None and stats.ttft_ms >= 0


async def test_stream_text_falls_back_before_the_first_token():
    from incanta.brain.llm import StreamStats

    llm, comps = client_with({
        "a": [FakeStream(["x"], fail_after=0)],     # dies before any text
        "b": [FakeStream([None, None])],            # opens but says nothing
        "c": [FakeStream(["ok"])],
    })
    stats = StreamStats()
    out = [t async for t in llm.stream_text([{"role": "user", "content": "x"}], stats=stats)]
    assert out == ["ok"]
    assert comps.calls == ["a", "b", "c"]
    assert stats.fallbacks == 2 and stats.target.endswith("c")


async def test_stream_text_does_not_restart_after_text_was_sent():
    llm, comps = client_with({"a": [FakeStream(["click 1 2\n", "more"], fail_after=1)], "b": [FakeStream(["no"])], "c": [None]})
    got = []
    with pytest.raises(openai.APIConnectionError):
        async for t in llm.stream_text([{"role": "user", "content": "x"}]):
            got.append(t)
    assert got == ["click 1 2\n"]
    assert comps.calls == ["a"]


def test_reasoning_effort_is_sent_only_when_set():
    target = Target("sarvam", "sarvam-105b", "", "")
    quick = LLMClient(settings(reasoning_effort="low"))
    default = LLMClient(settings())
    assert quick._params(target, [], None, {})["reasoning_effort"] == "low"
    assert "reasoning_effort" not in default._params(target, [], None, {})
