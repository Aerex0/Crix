"""Fakes and synthetic audio for the voice tests."""

from __future__ import annotations

import asyncio

import numpy as np

from incanta.voice.audio import FRAME_SAMPLES


def speechlike(n_frames: int, amp: float = 0.3, seed: int = 0) -> list[np.ndarray]:
    """Voiced-ish noise: 140 Hz pulse train + noise with 4 Hz syllable envelope."""
    rng = np.random.default_rng(seed)
    n = n_frames * FRAME_SAMPLES
    t = np.arange(n) / 16000
    voiced = np.sign(np.sin(2 * np.pi * 140 * t)) * 0.5 + rng.normal(0, 0.5, n)
    env = 0.6 + 0.4 * np.abs(np.sin(2 * np.pi * 4 * t))
    sig = (amp * voiced * env).astype(np.float32)
    return [sig[i * FRAME_SAMPLES:(i + 1) * FRAME_SAMPLES] for i in range(n_frames)]


def silence(n_frames: int, amp: float = 0.002, seed: int = 1) -> list[np.ndarray]:
    rng = np.random.default_rng(seed)
    return [rng.normal(0, amp, FRAME_SAMPLES).astype(np.float32) for _ in range(n_frames)]


class FakeMic:
    def __init__(self) -> None:
        self.q: asyncio.Queue[np.ndarray] = asyncio.Queue()

    def push(self, frames: list[np.ndarray]) -> None:
        for f in frames:
            self.q.put_nowait(f)

    async def read(self) -> np.ndarray:
        return await self.q.get()


class FakeVAD:
    """Energy threshold → probability. Deterministic."""

    name = "fake"

    def prob(self, frame: np.ndarray) -> float:
        return 0.95 if float(np.sqrt(np.mean(frame**2))) > 0.05 else 0.02

    def reset(self) -> None: ...


class FakePlayer:
    def __init__(self, level: float = 0.0) -> None:
        self.played: list[tuple[int, int]] = []
        self.stops = 0
        self._level = level
        self._done = asyncio.Event()
        self._done.set()
        self.auto_finish = False

    @property
    def playing(self) -> bool:
        return not self._done.is_set()

    @property
    def level(self) -> float:
        return self._level if self.playing else 0.0

    def play(self, audio: np.ndarray, rate: int) -> None:
        self.played.append((audio.size, rate))
        self._done.clear()
        if self.auto_finish:
            asyncio.get_running_loop().call_later(0.01, self._done.set)

    def finish(self) -> None:
        self._done.set()

    def stop(self) -> None:
        self.stops += 1
        self._done.set()

    async def wait_done(self) -> None:
        await self._done.wait()


class FakeTTS:
    name = "fake"

    def __init__(self) -> None:
        self.texts: list[str] = []

    def synthesize(self, text: str):
        self.texts.append(text)
        return np.zeros(2400, dtype=np.float32), 24000


class FakeSTT:
    name = "fake"

    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.calls = 0

    def transcribe(self, audio: np.ndarray) -> str:
        self.calls += 1
        return self.replies.pop(0) if self.replies else ""


class FakeAgent:
    def __init__(self, ctx, sentences: list[str] | None = None, delay: float = 0.0) -> None:
        self.ctx = ctx
        self.sentences = sentences or ["Sure.", "It is ten o'clock."]
        self.delay = delay
        self.turns: list[str] = []
        self.interrupted = 0

    async def run_turn(self, text: str):
        self.turns.append(text)
        for s in self.sentences:
            if self.delay:
                await asyncio.sleep(self.delay)
            yield s

    def interrupt(self) -> None:
        self.interrupted += 1

    def reset(self) -> None: ...


async def wait_for(cond, timeout: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.005)
