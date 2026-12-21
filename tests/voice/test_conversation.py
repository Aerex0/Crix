"""The voice runtime as a conversation: early transcripts, fast path, follow-ups, narration."""

from __future__ import annotations

import asyncio

import pytest
from voicefakes import FakeAgent, FakeMic, FakePlayer, FakeSTT, FakeTTS, FakeVAD, silence, speechlike, wait_for

from incanta.brain.router import RouterHit
from incanta.core.events import BUS
from incanta.core.tools import Risk, ToolRegistry, tool
from incanta.voice.runtime import RuntimeSettings, State, VoiceRuntime
from incanta.voice.vad import EndpointConfig


def router(text: str):
    return {
        "volume up": RouterHit("change_volume", {"delta": 10}),
        "pause": RouterHit("media_control", {"action": "pause"}),
    }.get(text.lower().strip(" ."))


def make_registry(log: list) -> ToolRegistry:
    reg = ToolRegistry()

    @tool(registry=reg, category="audio", risk=Risk.SAFE)
    def change_volume(delta: int) -> str:
        """Change volume."""
        log.append(("change_volume", delta))
        return f"Volume changed by {delta}."

    @tool(registry=reg, category="screen", risk=Risk.SAFE)
    def click_element(description: str) -> str:
        """Click."""
        log.append(("click_element", description))
        return f"Clicked {description!r}. Result: a dialog opened."

    return reg


class ToolAgent(FakeAgent):
    """Emits a tool call mid-turn, like the real agent does."""

    async def run_turn(self, text: str):
        self.turns.append(text)
        await asyncio.sleep(0.02)
        self.ctx.emit("tool_call", name="open_app", args={"name": "Settings"}, risk=1)
        await asyncio.sleep(0.02)
        yield "Done."


def build(replies, *, silence_ms=400, followup=6.0, agent_cls=FakeAgent, early="on", **settings):
    mic, player, stt, tts = FakeMic(), FakePlayer(), FakeSTT(replies), FakeTTS()
    player.auto_finish = True
    agents, calls = [], []

    def factory(ctx):
        agents.append(agent_cls(ctx, ["Sure."]))
        return agents[-1]

    rt = VoiceRuntime(
        mic=mic, player=player, vad=FakeVAD(), stt=stt, tts=tts, agent_factory=factory,
        settings=RuntimeSettings(earcons=False, followup_s=followup, early_mode=early, early_pause_ms=200,
                                 always_listening=True, **settings),
        endpoint=EndpointConfig(silence_ms=silence_ms, min_speech_ms=96, preroll_ms=200),
        echo=lambda role, text: None, router_match=router, registry=make_registry(calls),
    )
    return rt, mic, stt, tts, agents[0], calls


@pytest.fixture
async def running():
    tasks = []

    def start(rt):
        tasks.append(asyncio.create_task(rt.run_audio()))

    yield start
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.fixture
def events():
    got: list = []
    unsub = BUS.subscribe(got.append, {"speech_end", "transcript_final", "transcript", "barge_in", "reply"})
    yield got
    unsub()


async def say(mic, frames, dt=0.003):
    """Feed frames at a pace that lets worker threads run in between."""
    for f in frames:
        mic.push([f])
        await asyncio.sleep(dt)


def kinds(events, kind):
    return [e.data for e in events if e.kind == kind]


async def test_fast_path_acts_before_the_hangover(running, events):
    rt, mic, stt, tts, agent, _ = build(["volume up"], silence_ms=1500)
    running(rt)
    await wait_for(lambda: rt.state is State.LISTENING)
    await say(mic, silence(5) + speechlike(15) + silence(12))
    await wait_for(lambda: agent.turns == ["volume up"])
    end = kinds(events, "speech_end")[0]
    assert end["fast_path"] and end["hangover_skipped_ms"] > 1000
    assert kinds(events, "transcript_final")[0]["source"] == "fast_path"
    assert stt.calls == 1


async def test_early_transcript_is_used_for_ordinary_requests(running, events):
    rt, mic, stt, tts, agent, _ = build(["what time is it"], silence_ms=500)
    running(rt)
    await wait_for(lambda: rt.state is State.LISTENING)
    await say(mic, silence(5) + speechlike(15) + silence(20))
    await wait_for(lambda: agent.turns == ["what time is it"])
    final = kinds(events, "transcript_final")[0]
    assert final["source"] == "early" and stt.calls == 1
    assert not kinds(events, "speech_end")[0].get("fast_path")


async def test_resumed_speech_drops_the_early_transcript(running, events):
    rt, mic, stt, tts, agent, _ = build(["open the", "open the pod bay doors"], silence_ms=600)
    running(rt)
    await wait_for(lambda: rt.state is State.LISTENING)
    await say(mic, silence(5) + speechlike(15) + silence(9) + speechlike(10, seed=7) + silence(25))
    await wait_for(lambda: bool(agent.turns))
    assert agent.turns == ["open the pod bay doors"]


async def test_early_off_transcribes_once_at_the_end(running, events):
    rt, mic, stt, tts, agent, _ = build(["what time is it"], silence_ms=500, early="off")
    running(rt)
    await wait_for(lambda: rt.state is State.LISTENING)
    await say(mic, silence(5) + speechlike(15) + silence(20))
    await wait_for(lambda: bool(agent.turns))
    assert kinds(events, "transcript_final")[0]["source"] == "full"


async def test_telemetry_shares_a_turn_id(running, events):
    rt, mic, stt, tts, agent, _ = build(["what time is it"], early="off")
    running(rt)
    await wait_for(lambda: rt.state is State.LISTENING)
    await say(mic, silence(5) + speechlike(15) + silence(20))
    await wait_for(lambda: bool(kinds(events, "transcript_final")))
    end, final = kinds(events, "speech_end")[0], kinds(events, "transcript_final")[0]
    assert end["turn_id"] == final["turn_id"] == rt.ctx.state["turn_id"]
    assert final["t"] >= end["t"] and final["stt_ms"] >= 0


async def test_followup_ignores_speech_for_someone_else(running, events):
    rt, mic, stt, tts, agent, _ = build(["what time is it", "honey did you feed the cat", "and the date"], early="off")
    rt.s.always_listening = False
    running(rt)
    rt.start_listening("command", 5.0)
    await say(mic, silence(3) + speechlike(15) + silence(20))
    await wait_for(lambda: agent.turns == ["what time is it"])
    await wait_for(lambda: rt.state is State.LISTENING and rt._followup)
    await say(mic, speechlike(15, seed=2) + silence(20))
    await wait_for(lambda: any(e.get("ignored") for e in kinds(events, "transcript")))
    await wait_for(lambda: rt.state is State.LISTENING)
    assert rt._followup  # the rest of the window is still open
    await say(mic, speechlike(15, seed=3) + silence(20))
    await wait_for(lambda: len(agent.turns) == 2)
    assert agent.turns[-1] == "and the date"


async def test_a_little_more_repeats_the_last_adjustment(events):
    rt, mic, stt, tts, agent, calls = build([])
    await rt.registry.call("change_volume", {"delta": 10}, rt.ctx)
    await rt.handle_text("a little more")
    await rt.handle_text("again")
    await rt.handle_text("too much")
    assert calls == [("change_volume", 10), ("change_volume", 5), ("change_volume", 5), ("change_volume", -3)]
    assert agent.turns == []
    assert "Volume changed by 5." in tts.texts


async def test_the_other_one_clicks_the_next_candidate(events):
    rt, mic, stt, tts, agent, calls = build([])
    BUS.emit("ui_candidates", tool="click_element", args=[{"description": "1/0.1"}, {"description": "1/0.2"}], chosen=0)
    await rt.handle_text("no, the other one")
    assert calls == [("click_element", "1/0.2")]
    assert agent.turns == []
    assert tts.texts[-1] == "Clicked '1/0.2'."


async def test_unknown_followup_goes_to_the_agent():
    rt, mic, stt, tts, agent, calls = build([])
    await rt.handle_text("the other one")
    assert agent.turns == ["the other one"] and calls == []


async def test_stop_words_end_the_turn_without_the_agent():
    rt, mic, stt, tts, agent, calls = build([])
    await rt.handle_text("hold on")
    assert agent.turns == []


async def test_narration_speaks_progress_on_slow_turns():
    rt, mic, stt, tts, agent, _ = build([], agent_cls=ToolAgent, narration_after_s=0.0)
    await rt.handle_text("open settings and turn on wifi")
    await asyncio.sleep(0.05)
    assert "Opening Settings" in tts.texts


async def test_narration_can_be_turned_off():
    rt, mic, stt, tts, agent, _ = build([], agent_cls=ToolAgent, narration=False, narration_after_s=0.0)
    await rt.handle_text("open settings")
    await asyncio.sleep(0.05)
    assert "Opening Settings" not in tts.texts


async def test_barge_in_cancels_the_running_turn(running, events):
    rt, mic, stt, tts, agent, _ = build(["tell me a story"], early="off")
    agent.sentences, agent.delay = ["Once upon a time."] * 50, 0.02
    rt.player.auto_finish = False
    running(rt)
    await wait_for(lambda: rt.state is State.LISTENING)
    await say(mic, silence(3) + speechlike(15) + silence(20))
    await wait_for(lambda: rt.state is State.SPEAKING)
    turn = rt._turn
    await say(mic, speechlike(12, seed=9))
    await wait_for(lambda: bool(kinds(events, "barge_in")))
    await wait_for(lambda: turn.done())
    assert turn.cancelled() and agent.interrupted >= 1
    assert rt.state is State.LISTENING
