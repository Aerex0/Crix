"""The voice state machine with fake audio, models and agent."""

import asyncio

import numpy as np
import pytest
from voicefakes import FakeAgent, FakeMic, FakePlayer, FakeSTT, FakeTTS, FakeVAD, silence, speechlike, wait_for

from incanta.voice.runtime import RuntimeSettings, State, VoiceRuntime
from incanta.voice.vad import EndpointConfig
from incanta.voice.wakeword import WakeHit


class FakeWake:
    name = "fake"

    def __init__(self):
        self.fire = False

    def process(self, frame, prob):
        if self.fire:
            self.fire = False
            return WakeHit("incanta", 0.99)
        return None

    def reset(self): ...

    def close(self): ...


def build(stt_replies, *, agent_delay=0.0, sentences=None, followup=6.0, level=0.0, margin=2.5):
    mic, player, stt, tts, wake = FakeMic(), FakePlayer(level), FakeSTT(stt_replies), FakeTTS(), FakeWake()
    agents = []

    def factory(ctx):
        agents.append(FakeAgent(ctx, sentences, agent_delay))
        return agents[-1]

    rt = VoiceRuntime(
        mic=mic, player=player, vad=FakeVAD(), stt=stt, tts=tts, wake=wake, agent_factory=factory,
        settings=RuntimeSettings(earcons=False, followup_s=followup, barge_min_ms=96, echo_margin=margin),
        endpoint=EndpointConfig(silence_ms=200, min_speech_ms=96, preroll_ms=200),
        echo=lambda role, text: None,
    )
    return rt, mic, player, stt, tts, wake, agents[0]


@pytest.fixture
async def running():
    tasks = []

    def start(rt):
        tasks.append(asyncio.create_task(rt.run_audio()))

    yield start
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def test_wake_listen_reply_followup(running):
    rt, mic, player, stt, tts, wake, agent = build(["what time is it"])
    running(rt)
    await wait_for(lambda: rt.state is State.IDLE)
    wake.fire = True
    mic.push(silence(1))
    await wait_for(lambda: rt.state is State.LISTENING)
    mic.push(speechlike(15) + silence(10))
    await wait_for(lambda: rt.state is State.SPEAKING)
    assert agent.turns == ["what time is it"]
    await wait_for(lambda: len(tts.texts) == 2)
    assert tts.texts == ["Sure.", "It is ten o'clock."]
    player.finish()
    # follow-up window: listening again without a wake word
    await wait_for(lambda: rt.state is State.LISTENING)
    assert rt._purpose == "command" and rt._deadline is not None
    assert rt.latencies and rt.latencies[0]["first_audio_ms"] < 1000


async def test_barge_in_stops_playback_and_interrupts(running):
    rt, mic, player, stt, tts, wake, agent = build(["tell me a story", "stop talking and open firefox"],
                                                    sentences=["Once upon a time."] + ["More story."] * 50,
                                                    agent_delay=0.02)
    running(rt)
    await rt.control("toggle")  # push-to-talk instead of wake word
    assert rt.state is State.LISTENING
    mic.push(speechlike(15) + silence(10))
    await wait_for(lambda: rt.state is State.SPEAKING)
    turn = rt._turn
    mic.push(speechlike(5))  # user talks over Incanta
    await wait_for(lambda: rt.state is State.LISTENING)
    assert player.stops >= 1 and agent.interrupted == 1
    await wait_for(lambda: turn.done())
    assert turn.cancelled()
    spoken_before = len(tts.texts)
    # the barge-in audio is kept: the utterance continues and becomes the next turn
    mic.push(speechlike(10) + silence(10))
    await wait_for(lambda: len(agent.turns) == 2)
    assert agent.turns[1] == "stop talking and open firefox"
    assert spoken_before < 50


async def test_echo_does_not_barge_in(running):
    # Loud speakers: mic level ~ playback level. The echo guard must ignore it.
    rt, mic, player, stt, tts, wake, agent = build(["hi"], level=0.5)
    running(rt)
    await rt.control("toggle")
    mic.push(speechlike(15) + silence(10))
    await wait_for(lambda: rt.state is State.SPEAKING)
    mic.push(speechlike(20, amp=0.3))  # rms ~0.12 < 0.5 * 2.5
    await asyncio.sleep(0.1)
    assert rt.state is State.SPEAKING and player.stops == 0


async def test_cancel_phrase_skips_agent(running):
    rt, mic, player, stt, tts, wake, agent = build(["never mind"])
    running(rt)
    await rt.control("toggle")
    mic.push(speechlike(15) + silence(10))
    await wait_for(lambda: stt.calls == 1)
    await wait_for(lambda: rt.state is State.IDLE)
    assert agent.turns == []


async def test_listen_timeout_returns_to_idle(running):
    rt, mic, *_ = build([])
    rt.s.listen_timeout_s = 0.05
    running(rt)
    await rt.control("toggle")
    await asyncio.sleep(0.08)
    mic.push(silence(3))
    await wait_for(lambda: rt.state is State.IDLE)


async def test_voice_confirm_inside_turn(running):
    rt, mic, player, stt, tts, wake, agent = build(["delete the file", "yes do it"])
    player.auto_finish = True
    results = []

    async def run_turn(text):
        results.append(await rt.ctx.confirm("delete ~/x", 3))
        yield "Deleted." if results[-1] else "Okay, I won't."

    agent.run_turn = run_turn
    running(rt)
    await rt.control("toggle")
    mic.push(speechlike(15) + silence(10))
    await wait_for(lambda: rt.state is State.LISTENING and rt._purpose == "confirm")
    assert "delete" in tts.texts[0]
    mic.push(speechlike(10) + silence(10))
    await wait_for(lambda: results == [True])
    await wait_for(lambda: "Deleted." in tts.texts)


async def test_saying_no_during_a_countdown_cancels_it(running):
    rt, mic, player, stt, tts, wake, agent = build(["press send", "no stop"])
    player.auto_finish = True
    results = []

    async def run_turn(text):
        results.append(await rt.broker.countdown("Pressing Send", 3, emit=rt.ctx.emit))
        yield "Sent." if results[-1] else "Stopped."

    agent.run_turn = run_turn
    running(rt)
    await rt.control("toggle")
    mic.push(speechlike(15) + silence(10))
    await wait_for(lambda: rt.state is State.LISTENING and rt._purpose == "confirm")
    mic.push(speechlike(10) + silence(10))
    await wait_for(lambda: results == [False])
    await wait_for(lambda: "Stopped." in tts.texts)


async def test_dictation_mode(running):
    rt, mic, player, stt, tts, wake, agent = build(["start dictation", "hello world period", "stop dictation"])
    player.auto_finish = True
    typed = []

    class In:
        def type_text(self, t):
            typed.append(t)

        def key(self, k):
            typed.append(k)

    rt.dictation._backend = In()
    running(rt)
    await rt.control("toggle")
    mic.push(speechlike(15) + silence(10))
    await wait_for(lambda: rt.state is State.DICTATING)
    mic.push(speechlike(10) + silence(10))
    await wait_for(lambda: typed == ["hello world."])
    mic.push(speechlike(10) + silence(10))
    await wait_for(lambda: rt.state is State.IDLE)
    assert agent.turns == []


async def test_submit_from_ui_runs_turn():
    rt, mic, player, stt, tts, wake, agent = build([])
    player.auto_finish = True
    await rt.submit("open firefox")
    await wait_for(lambda: agent.turns == ["open firefox"])
    await wait_for(lambda: rt.state is State.LISTENING)  # follow-up window


def test_no_mic_flag_is_accepted():
    from incanta.voice.runtime import _parse

    assert _parse(["--no-mic"]).no_mic is True
