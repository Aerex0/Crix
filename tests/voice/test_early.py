"""Early transcription: start in the pause, keep it only if nothing else was said."""

from __future__ import annotations

import asyncio
import time

import numpy as np
import pytest
from voicefakes import FakeVAD, silence, speechlike

from incanta.brain.router import RouterHit
from incanta.voice.audio import FRAME_SAMPLES
from incanta.voice.early import EarlyTranscriber, check_mode, early_enabled, early_route
from incanta.voice.vad import EndpointConfig, Endpointer


class SlowSTT:
    name = "fake"

    def __init__(self, text: str = "volume up", delay: float = 0.0) -> None:
        self.text, self.delay, self.calls = text, delay, 0

    def transcribe(self, audio: np.ndarray) -> str:
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        return self.text


def soft(n: int, amp: float = 0.008, seed: int = 3) -> list[np.ndarray]:
    """Audible but under the voice bar: a trailing-off last word over a quiet room."""
    rng = np.random.default_rng(seed)
    return [rng.normal(0, amp, FRAME_SAMPLES).astype(np.float32) for _ in range(n)]


def drive(early: EarlyTranscriber, ep: Endpointer, frames: list[np.ndarray]) -> list[str]:
    vad, events = FakeVAD(), []
    for f in frames:
        p = vad.prob(f)
        ev = ep.feed(f, p)
        if ev is not None:
            events.append(ev.kind.value)
            if ev.kind.value == "end":
                break
        early.feed(f, p, ep.snapshot)
    return events


def endpointer(silence_ms: int = 600) -> Endpointer:
    return Endpointer(EndpointConfig(silence_ms=silence_ms, min_speech_ms=96, preroll_ms=200))


async def test_starts_in_the_pause_and_is_used_when_only_quiet_follows():
    stt = SlowSTT("volume up")
    early, ep = EarlyTranscriber(stt.transcribe, pause_ms=200), endpointer()
    drive(early, ep, silence(10) + speechlike(15) + silence(8))
    assert early.stats.started == 1 and early.pending
    drive(early, ep, silence(4))
    assert await early.take() == "volume up"
    assert stt.calls == 1 and early.stats.used == 1


async def test_speech_resuming_discards_the_early_run():
    stt = SlowSTT("open the")
    early, ep = EarlyTranscriber(stt.transcribe, pause_ms=200), endpointer()
    drive(early, ep, silence(10) + speechlike(15) + silence(8))
    assert early.stats.started == 1
    drive(early, ep, speechlike(5, seed=4))
    assert early.stats.discarded == 1 and not early.pending
    assert await early.take() is None


async def test_soft_last_word_counts_as_going_on():
    # Under the VAD's voice bar (the endpointer would call it silence), but
    # clearly above the room: the early transcript would miss that word.
    stt = SlowSTT("and close")
    early, ep = EarlyTranscriber(stt.transcribe, pause_ms=200), endpointer()
    drive(early, ep, silence(20) + speechlike(15) + silence(8))
    assert early.stats.started == 1
    assert FakeVAD().prob(soft(1)[0]) < 0.5
    drive(early, ep, soft(4))
    assert early.stats.discarded == 1
    assert await early.take() is None


async def test_soft_sound_resets_the_pause_timer():
    stt = SlowSTT()
    early, ep = EarlyTranscriber(stt.transcribe, pause_ms=200), endpointer()
    drive(early, ep, silence(20) + speechlike(15) + soft(10))
    assert early.stats.started == 0  # still "talking", softly


async def test_restarts_after_a_second_pause():
    stt = SlowSTT("open firefox")
    early, ep = EarlyTranscriber(stt.transcribe, pause_ms=200), endpointer(silence_ms=900)
    drive(early, ep, silence(10) + speechlike(15) + silence(8))
    await asyncio.sleep(0.05)  # first run finishes
    drive(early, ep, speechlike(8, seed=5) + silence(8))
    assert early.stats.started == 2 and early.stats.discarded == 1
    assert await early.take() == "open firefox"


async def test_short_blip_is_not_transcribed():
    stt = SlowSTT()
    early = EarlyTranscriber(stt.transcribe, pause_ms=200)
    for f in speechlike(2):
        early.feed(f, 0.95, lambda: np.zeros(1600, np.float32))
    for f in silence(10):
        early.feed(f, 0.02, lambda: np.zeros(1600, np.float32))
    assert early.stats.started == 0


async def test_on_ready_fires_with_the_text():
    got: list[str] = []
    stt = SlowSTT("pause")
    early, ep = EarlyTranscriber(stt.transcribe, pause_ms=200, on_ready=got.append), endpointer()
    drive(early, ep, silence(10) + speechlike(15) + silence(8))
    for _ in range(100):
        if got:
            break
        await asyncio.sleep(0.005)
    assert got == ["pause"]


async def test_failed_early_run_falls_back():
    def boom(audio):
        raise RuntimeError("cuda died")

    early, ep = EarlyTranscriber(boom, pause_ms=200), endpointer()
    drive(early, ep, silence(10) + speechlike(15) + silence(8))
    assert early.stats.started == 1
    assert await early.take() is None


def test_no_loop_means_no_early_run():
    early = EarlyTranscriber(SlowSTT().transcribe, pause_ms=200)
    assert early._start(np.zeros(16000, np.float32)) is False


async def test_saves_the_transcription_time():
    """End of utterance → transcript, with and without the early run, on a 250 ms STT."""
    frames = silence(10) + speechlike(15) + silence(19)  # 600 ms hangover at 32 ms frames

    async def run(use_early: bool) -> float:
        stt = SlowSTT("volume up", delay=0.25)
        early, ep, vad = EarlyTranscriber(stt.transcribe, pause_ms=200), endpointer(600), FakeVAD()
        audio = None
        for f in frames:
            p = vad.prob(f)
            ev = ep.feed(f, p)
            if ev is not None and ev.kind.value == "end":
                audio = ev.audio
                break
            if use_early:
                early.feed(f, p, ep.snapshot)
            await asyncio.sleep(0.032)  # real time: the early run works during the hangover
        assert audio is not None
        t0 = time.perf_counter()
        text = await early.take() if use_early else None
        if text is None:
            text = await asyncio.to_thread(stt.transcribe, audio)
        assert text == "volume up"
        return (time.perf_counter() - t0) * 1000

    late, soon = await run(False), await run(True)
    assert late > 200
    assert soon < 60, (late, soon)


def test_modes():
    assert check_mode(True) == "on" and check_mode("off") == "off" and check_mode(None) == "auto"
    with pytest.raises(ValueError):
        check_mode("sometimes")

    class Api:
        name = "openai-compatible"
        url = "https://example.invalid"

    assert early_enabled(SlowSTT(), "auto")
    assert not early_enabled(Api(), "auto")
    assert early_enabled(Api(), "on")
    assert not early_enabled(SlowSTT(), "off")
    assert not early_enabled(None, "on")


def fake_match(text: str):
    table = {
        "volume up": RouterHit("change_volume", {"delta": 10}),
        "stop": RouterHit("__interrupt__", interrupt=True),
        "open firefox": RouterHit("open_app", {"name": "firefox"}),
        "lock": RouterHit("lock_screen"),
        "pause": RouterHit("media_control", {"action": "pause"}),
    }
    return table.get(text.lower().strip(" .!"))


def test_early_route_only_takes_safe_whole_commands():
    assert early_route("Volume up.", fake_match).tool == "change_volume"
    assert early_route("pause", fake_match).tool == "media_control"
    assert early_route("stop", fake_match).interrupt
    assert early_route("open firefox", fake_match) is None  # opening things waits for the real end
    assert early_route("lock", fake_match) is None
    assert early_route("delete", fake_match) is None
    assert early_route("volume up and", fake_match) is None
    assert early_route("volume up,", fake_match) is None
    assert early_route("", fake_match) is None


def test_early_route_survives_a_broken_matcher():
    def broken(text):
        raise RuntimeError("no registry")

    assert early_route("volume up", broken) is None
