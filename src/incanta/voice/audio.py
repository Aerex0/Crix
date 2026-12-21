"""Microphone input and interruptible playback.

* ``MicStream``: 16 kHz mono float32 frames from sounddevice. The PortAudio
  callback thread pushes frames into an asyncio queue; a ring buffer keeps the
  last couple of seconds for pre-roll (so the first syllable is never lost).
* ``Player``: one long-lived output stream fed by a queue of chunks. ``play``
  enqueues and returns at once (so the next sentence can be synthesized while
  this one plays), ``stop`` silences it within one audio block (barge-in).

Config:
    voice.audio.input_device   = ""     # name substring or index; "" = system default
    voice.audio.output_device  = ""
    voice.audio.output_rate    = 24000
    voice.audio.frame_ms       = 32     # 512 samples, what Silero expects
    voice.audio.preroll_ms     = 400
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections import deque
from typing import Any, Protocol

import numpy as np

log = logging.getLogger("incanta.voice.audio")

SAMPLE_RATE = 16000
FRAME_SAMPLES = 512  # 32 ms @ 16 kHz


# ----------------------------------------------------------------- helpers
def rms(x: np.ndarray) -> float:
    if x.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(x, dtype=np.float64))))


def resample(audio: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """Linear-interpolation resampler. Plenty for speech and earcons."""
    audio = np.asarray(audio, dtype=np.float32).reshape(-1)
    if src_rate == dst_rate or audio.size == 0:
        return audio
    n_out = int(round(audio.size * dst_rate / src_rate))
    x_old = np.linspace(0.0, 1.0, num=audio.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=n_out, endpoint=False)
    return np.interp(x_new, x_old, audio).astype(np.float32)


def _resolve_device(spec: Any, kind: str) -> int | str | None:
    """Config value → sounddevice device. Accepts index, exact name or substring."""
    if spec in (None, "", "default"):
        return None
    if isinstance(spec, int) or (isinstance(spec, str) and spec.isdigit()):
        return int(spec)
    try:
        import sounddevice as sd

        key = "max_input_channels" if kind == "input" else "max_output_channels"
        for idx, dev in enumerate(sd.query_devices()):
            if dev[key] > 0 and str(spec).lower() in dev["name"].lower():
                return idx
    except Exception:  # noqa: BLE001
        log.debug("device query failed", exc_info=True)
    log.warning("%s device %r not found; using default", kind, spec)
    return None


class RingBuffer:
    """Fixed-size float32 ring buffer (thread-safe)."""

    def __init__(self, capacity: int) -> None:
        self._buf = np.zeros(max(1, capacity), dtype=np.float32)
        self._pos = 0
        self._filled = 0
        self._lock = threading.Lock()

    @property
    def capacity(self) -> int:
        return self._buf.size

    def write(self, x: np.ndarray) -> None:
        x = np.asarray(x, dtype=np.float32).reshape(-1)
        with self._lock:
            if x.size >= self._buf.size:
                self._buf[:] = x[-self._buf.size:]
                self._pos = 0
                self._filled = self._buf.size
                return
            end = self._pos + x.size
            if end <= self._buf.size:
                self._buf[self._pos:end] = x
            else:
                k = self._buf.size - self._pos
                self._buf[self._pos:] = x[:k]
                self._buf[: x.size - k] = x[k:]
            self._pos = end % self._buf.size
            self._filled = min(self._buf.size, self._filled + x.size)

    def read_last(self, n: int) -> np.ndarray:
        with self._lock:
            n = min(n, self._filled)
            if n <= 0:
                return np.zeros(0, dtype=np.float32)
            start = (self._pos - n) % self._buf.size
            if start + n <= self._buf.size:
                return self._buf[start:start + n].copy()
            return np.concatenate([self._buf[start:], self._buf[: (start + n) % self._buf.size]])

    def clear(self) -> None:
        with self._lock:
            self._pos = 0
            self._filled = 0


# -------------------------------------------------------------------- mic
class FrameSource(Protocol):
    async def read(self) -> np.ndarray: ...


class MicStream:
    """Async microphone: ``await mic.read()`` returns one 512-sample frame."""

    def __init__(
        self,
        device: Any = None,
        *,
        frame_samples: int = FRAME_SAMPLES,
        preroll_ms: int = 400,
        max_queue: int = 400,
    ) -> None:
        self.device = device
        self.frame_samples = frame_samples
        self.ring = RingBuffer(SAMPLE_RATE * 3)
        self.preroll_samples = SAMPLE_RATE * preroll_ms // 1000
        self._queue: asyncio.Queue[np.ndarray] = asyncio.Queue(maxsize=max_queue)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stream: Any = None
        self.dropped = 0

    @classmethod
    def from_config(cls) -> "MicStream":
        from incanta.config import get_config

        cfg = get_config()
        frame_ms = int(cfg.get("voice.audio.frame_ms", 32))
        return cls(
            _resolve_device(cfg.get("voice.audio.input_device", ""), "input"),
            frame_samples=SAMPLE_RATE * frame_ms // 1000,
            preroll_ms=int(cfg.get("voice.audio.preroll_ms", 400)),
        )

    def _callback(self, indata: np.ndarray, frames: int, time_info: Any, status: Any) -> None:
        if status:
            log.debug("mic status: %s", status)
        frame = indata[:, 0].astype(np.float32, copy=True)
        self.ring.write(frame)
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._put, frame)

    def _put(self, frame: np.ndarray) -> None:
        if self._queue.full():
            self.dropped += 1
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        self._queue.put_nowait(frame)

    async def start(self) -> None:
        import sounddevice as sd

        self._loop = asyncio.get_running_loop()
        self._stream = sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="float32",
            blocksize=self.frame_samples,
            device=self.device,
            callback=self._callback,
            latency="low",
        )
        self._stream.start()

    async def read(self) -> np.ndarray:
        return await self._queue.get()

    def preroll(self, samples: int | None = None) -> np.ndarray:
        return self.ring.read_last(samples or self.preroll_samples)

    def drain(self) -> None:
        """Drop queued frames (e.g. after a long blocking step)."""
        while not self._queue.empty():
            self._queue.get_nowait()

    async def stop(self) -> None:
        if self._stream is not None:
            stream, self._stream = self._stream, None
            await asyncio.to_thread(_close_stream, stream)
        self._loop = None


def _close_stream(stream: Any) -> None:
    try:
        stream.stop()
        stream.close()
    except Exception:  # noqa: BLE001
        log.debug("stream close failed", exc_info=True)


# ----------------------------------------------------------------- player
class AudioSink(Protocol):
    @property
    def playing(self) -> bool: ...
    @property
    def level(self) -> float: ...
    def play(self, audio: np.ndarray, sample_rate: int) -> None: ...
    def stop(self) -> None: ...
    async def wait_done(self) -> None: ...


class Player:
    """Gapless, interruptible playback queue on one persistent output stream."""

    def __init__(self, device: Any = None, *, rate: int = 24000, block: int = 480) -> None:
        self.device = device
        self.rate = rate
        self.block = block  # 20 ms @ 24 kHz: stop() latency
        self._chunks: deque[np.ndarray] = deque()
        self._cur: np.ndarray | None = None
        self._cur_pos = 0
        self._lock = threading.Lock()
        self._stream: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._idle = threading.Event()
        self._idle.set()
        self._async_idle: asyncio.Event | None = None
        self._level = 0.0
        self.generation = 0  # bumps on stop(), lets callers detect interruption

    @classmethod
    def from_config(cls) -> "Player":
        from incanta.config import get_config

        cfg = get_config()
        return cls(
            _resolve_device(cfg.get("voice.audio.output_device", ""), "output"),
            rate=int(cfg.get("voice.audio.output_rate", 24000)),
        )

    # -- state
    @property
    def playing(self) -> bool:
        return not self._idle.is_set()

    @property
    def level(self) -> float:
        """RMS of the block most recently sent to the speakers."""
        return self._level if self.playing else 0.0

    # -- control
    def _ensure_stream(self) -> None:
        if self._stream is not None:
            return
        import sounddevice as sd

        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None
        self._stream = sd.OutputStream(
            samplerate=self.rate,
            channels=1,
            dtype="float32",
            blocksize=self.block,
            device=self.device,
            callback=self._callback,
            latency="low",
        )
        self._stream.start()

    def play(self, audio: np.ndarray, sample_rate: int) -> None:
        data = resample(audio, sample_rate, self.rate)
        if data.size == 0:
            return
        self._ensure_stream()
        with self._lock:
            self._chunks.append(data)
            self._idle.clear()
            if self._async_idle is not None:
                self._async_idle.clear()

    def stop(self) -> None:
        with self._lock:
            self._chunks.clear()
            self._cur = None
            self._cur_pos = 0
            self.generation += 1
        self._set_idle()

    async def wait_done(self) -> None:
        if self._idle.is_set():
            return
        if self._async_idle is None:
            self._async_idle = asyncio.Event()
            self._loop = asyncio.get_running_loop()
        while not self._idle.is_set():
            self._async_idle.clear()
            await self._async_idle.wait()

    def play_blocking(self, audio: np.ndarray, sample_rate: int) -> None:
        self.play(audio, sample_rate)
        self._idle.wait()

    def close(self) -> None:
        self.stop()
        if self._stream is not None:
            stream, self._stream = self._stream, None
            _close_stream(stream)

    # -- internals
    def _set_idle(self) -> None:
        self._idle.set()
        self._level = 0.0
        ev, loop = self._async_idle, self._loop
        if ev is not None and loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(ev.set)

    def _callback(self, outdata: np.ndarray, frames: int, time_info: Any, status: Any) -> None:
        out = outdata[:, 0]
        filled = 0
        with self._lock:
            while filled < frames:
                if self._cur is None:
                    if not self._chunks:
                        break
                    self._cur = self._chunks.popleft()
                    self._cur_pos = 0
                n = min(frames - filled, self._cur.size - self._cur_pos)
                out[filled:filled + n] = self._cur[self._cur_pos:self._cur_pos + n]
                filled += n
                self._cur_pos += n
                if self._cur_pos >= self._cur.size:
                    self._cur = None
            finished = filled < frames and self._cur is None and not self._chunks
        out[filled:] = 0.0
        if filled:
            self._level = rms(out[:filled])
        if finished and not self._idle.is_set():
            self._set_idle()
