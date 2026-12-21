"""The decider: heuristics are the floor, models only improve on them, within a deadline."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from incanta.brain.decider import (
    CHOICE,
    Decider,
    Heuristics,
    LLMBackend,
    OllamaBackend,
    Question,
    Verdict,
    build_decider,
    build_prompt,
    parse_answer,
)


def known(text: str):
    return object() if text.lower().strip(" .") in {"volume up", "pause", "next track"} else None


@pytest.fixture
def decider() -> Decider:
    return Decider(heuristics=Heuristics(match=known))


@pytest.mark.parametrize("text", [
    "volume up", "Incanta, what's on my calendar", "open the downloads folder", "can you mute it",
    "what's the weather tomorrow?", "a little more", "no, the other one", "and then close it", "stop",
    "thanks", "please read that again",
])
async def test_addressed_yes(decider, text):
    v = await decider.addressed(text, since_reply_s=1.5)
    assert v.yes, (text, v)


@pytest.mark.parametrize("text", [
    "honey did you feed the cat", "yeah I'll be there in ten minutes", "she said it was fine",
    "uh huh", "hmm",
    "so I was thinking that maybe we could get dinner at that place on fifth street sometime later this week if you are free",
    "",
])
async def test_addressed_no(decider, text):
    v = await decider.addressed(text, since_reply_s=1.5)
    assert not v.yes, (text, v)


async def test_filler_counts_when_i_asked_a_question(decider):
    v = await decider.addressed("yeah", since_reply_s=1.0, last_reply="Should I close the other tabs too?")
    assert v.yes


@pytest.mark.parametrize("text,want", [
    ("stop", True), ("no, stop", True), ("never mind", True), ("hold on", True), ("cancel that", True),
    ("stop the music", False), ("open firefox", False),
])
async def test_wants_stop(decider, text, want):
    assert (await decider.wants_stop(text)).yes is want


async def test_step_done_and_plan_stale(decider):
    assert (await decider.step_done("open the settings window", "Settings window opened")).yes
    assert not (await decider.step_done("save the file", "Error: permission denied")).yes
    assert (await decider.plan_stale("click Save then close", "A sign in dialog appeared")).yes
    assert not (await decider.plan_stale("click Save", "")).yes


async def test_pick(decider):
    v = await decider.pick("which button?", ["Save draft", "Send now", "Discard"], "the draft one")
    assert v.answer == "Save draft"
    v = await decider.pick("which?", ["a", "b", "c"], "the second one")
    assert v.answer == "b"
    v = await decider.pick("which?", ["a", "b", "c"], "the last one")
    assert v.answer == "c"
    assert (await decider.pick("which?", [], "x")).answer is None


class FakeBackend:
    name = "fake"

    def __init__(self, verdict: Verdict | None = None, delay: float = 0.0, error: Exception | None = None):
        self.verdict, self.delay, self.error, self.calls = verdict, delay, error, 0

    async def judge(self, q: Question):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return self.verdict


async def test_model_overrides_an_unsure_heuristic():
    backend = FakeBackend(Verdict(True, 0.9, "fake"))
    d = Decider(backend, heuristics=Heuristics(match=known))
    v = await d.addressed("the blue one I guess maybe", since_reply_s=10)
    assert v.yes and v.backend == "fake" and backend.calls == 1


async def test_sure_heuristic_skips_the_model():
    backend = FakeBackend(Verdict(False, 0.99, "fake"))
    d = Decider(backend, heuristics=Heuristics(match=known))
    v = await d.addressed("Incanta, open firefox")
    assert v.yes and backend.calls == 0


async def test_timeout_and_errors_fall_back_to_heuristics():
    d = Decider(FakeBackend(Verdict(True, 1.0, "fake"), delay=1.0), heuristics=Heuristics(match=known), timeout_s=0.05)
    v = await d.addressed("honey where are my keys")
    assert not v.yes and v.backend == "heuristic" and "timed out" in v.reason
    d = Decider(FakeBackend(error=RuntimeError("down")), heuristics=Heuristics(match=known))
    v = await d.addressed("honey where are my keys")
    assert not v.yes and "failed" in v.reason


async def test_less_confident_model_cannot_flip_the_floor():
    d = Decider(FakeBackend(Verdict(True, 0.6, "fake")), heuristics=Heuristics(match=known))
    v = await d.addressed("she said it was fine")
    assert not v.yes


async def test_model_never_talks_the_user_out_of_stopping():
    d = Decider(FakeBackend(Verdict(False, 1.0, "fake")), heuristics=Heuristics(match=known), trust_heuristics_above=1.1)
    assert (await d.wants_stop("hold on")).yes


def test_parse_answer():
    yn = Question("x", "?", "t")
    assert parse_answer('{"answer": true, "confidence": 0.8}', yn, "m").answer is True
    assert parse_answer('sure: {"answer": "no", "confidence": 2}', yn, "m").confidence == 1.0
    assert parse_answer("yes", yn, "m") is None
    assert parse_answer('{"answer": "maybe"}', yn, "m") is None
    ch = Question("pick", "?", "t", CHOICE, ("a", "b"))
    assert parse_answer('{"answer": "b", "confidence": 0.7}', ch, "m").answer == "b"
    assert parse_answer('{"answer": "c", "confidence": 0.7}', ch, "m") is None


def test_prompt_is_small():
    q = Question("addressed", "Was it for me?", "x" * 5000, context={"last_reply": "y" * 5000, "obj": object()})
    assert len(build_prompt(q)) < 1500


class FakeHTTP:
    def __init__(self, content: str):
        self.content, self.bodies = content, []

    async def post(self, url, json=None):
        self.bodies.append((url, json))
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"message": {"content": self.content}})


async def test_ollama_backend_sends_a_schema():
    http = FakeHTTP(json.dumps({"answer": True, "confidence": 0.93}))
    backend = OllamaBackend("http://localhost:11434/", "tiny", client=http)
    v = await backend.judge(Question("addressed", "for me?", "turn it up"))
    assert v.yes and v.backend == "ollama"
    url, body = http.bodies[0]
    assert url.endswith("/api/chat") and body["model"] == "tiny" and body["format"]["required"] == ["answer", "confidence"]
    assert body["stream"] is False


async def test_llm_backend_asks_for_json():
    calls = []

    class FakeLLM:
        async def chat(self, messages, **kw):
            calls.append(kw)
            msg = SimpleNamespace(content='{"answer": false, "confidence": 0.8}')
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    v = await LLMBackend(FakeLLM()).judge(Question("step_done", "done?", "nothing"))
    assert v.answer is False and calls[0]["response_format"] == {"type": "json_object"}


def test_build_from_config():
    class Cfg(dict):
        def get(self, key, default=None):
            return super().get(key, default)

    assert build_decider(Cfg()).backend is None
    d = build_decider(Cfg({"decider.backend": "ollama", "decider.timeout_ms": 250, "decider.ollama_model": "m"}))
    assert isinstance(d.backend, OllamaBackend) and d.backend.model == "m" and d.timeout_s == 0.25
    assert isinstance(build_decider(Cfg({"decider.backend": "llm"})).backend, LLMBackend)
    assert build_decider(Cfg({"decider.backend": "nonsense"})).backend is None
