"""The frame ring: a small, always-fresh history of what the screen showed.

A daemon thread ticks at ``fps``: it asks the backend for a thumbnail, lets
the change gate decide, and only on a change (or the 2 s heartbeat) turns
pixels into a ``Frame``. Callers never wait on a capture to know whether the
screen reacted to an input: ``latest_change_after(t)`` answers from memory,
and ``wait_change_after(t, timeout)`` sleeps until the next change lands.

Older frames are JPEG-encoded and their raw pixels dropped, so eight frames
cost a few hundred kilobytes, not eight full screenshots.
"""

from __future__ import annotations

import asyncio
import logging
import os
import resource
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable

from incanta.perception.capture.backends import Backend, BackendError
from incanta.perception.capture.frame import Frame, Grab, Thumb
from incanta.perception.capture.gate import ChangeGate, Decision, GateConfig
from incanta.perception.screen import Rect

log = logging.getLogger("incanta.perception.capture")

_CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


@dataclass
class RingConfig:
    fps: float = 4.0
    size: int = 8
    idle_stop: float = 30.0     # seconds without use before the loop stops itself (0 = never)
    max_side: int = 1280
    quality: int = 70
    keep_raw: int = 2           # newest frames that keep raw pixels; older ones are encoded
    heartbeat_reuse: float = 0.25  # below this drift a heartbeat reuses the previous pixels
    max_errors: int = 5


def _proc_cpu(pid: int) -> float:
    """CPU seconds a live child has used (Linux /proc)."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            parts = f.read().rsplit(")", 1)[1].split()
        return (int(parts[11]) + int(parts[12])) / _CLK_TCK
    except (OSError, IndexError, ValueError):
        return 0.0


def _children_cpu() -> float:
    ru = resource.getrusage(resource.RUSAGE_CHILDREN)
    return ru.ru_utime + ru.ru_stime


class FrameRing:
    def __init__(self, backend: Backend, gate: GateConfig | None = None, cfg: RingConfig | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.backend = backend
        self.cfg = cfg or RingConfig()
        self.gate = ChangeGate(gate or GateConfig())
        self.clock = clock
        self._frames: deque[Frame] = deque(maxlen=max(1, self.cfg.size))
        self._lock = threading.RLock()
        self._waiters: list[tuple[float, asyncio.AbstractEventLoop, asyncio.Future[Frame | None]]] = []
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._seq = 0
        self._errors = 0
        self.last_used = clock()
        self.last_tick = 0.0
        self.last_input: float | None = None
        self._reacted_to: float | None = None
        self.on_change: Callable[[Frame], None] | None = None
        self.on_reaction: Callable[[Frame, float], None] | None = None
        self.on_stop: Callable[["FrameRing"], None] | None = None
        self._stats: dict[str, float] = {"ticks": 0, "changes": 0, "heartbeats": 0, "grabs": 0, "errors": 0,
                                         "tick_wall": 0.0, "grab_wall": 0.0}
        self._cpu0: tuple[float, float, float, float] | None = None

    # -- lifecycle ---------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    @property
    def fps(self) -> float:
        return max(0.2, float(self.cfg.fps))

    def start(self) -> "FrameRing":
        """Start the backend (raises ``BackendError``) and the tick thread."""
        if self.running:
            return self
        self.backend.start()
        self._stop.clear()
        self.last_used = self.clock()
        self._cpu0 = (time.monotonic(), 0.0, _children_cpu(), self._helper_cpu())
        self._thread = threading.Thread(target=self._loop, name=f"incanta-capture-{self.backend.name}", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=3)
        self._thread = None
        try:
            self.backend.stop()
        except Exception:  # noqa: BLE001
            log.debug("backend stop failed", exc_info=True)
        self._wake_all(None)
        if self.on_stop is not None:
            self.on_stop(self)

    def touch(self) -> None:
        """Mark the ring as in use, postponing the idle stop."""
        self.last_used = self.clock()

    def note_input(self, t: float) -> None:
        """An input was posted at monotonic ``t``; the next change after it is its reaction."""
        self.last_input = t
        self.touch()

    def _loop(self) -> None:
        cpu_thread0 = time.thread_time()
        period = 1.0 / self.fps
        try:
            while not self._stop.is_set():
                t0 = time.monotonic()
                try:
                    self.step()
                    self._errors = 0
                except Exception as e:  # noqa: BLE001 - one bad tick must not kill capture
                    self._errors += 1
                    self._stats["errors"] += 1
                    log.debug("capture tick failed: %s", e)
                    if self._errors >= self.cfg.max_errors or getattr(self.backend, "closed", False):
                        log.warning("screen capture stopped: %s", e)
                        break
                self._stats["tick_wall"] += time.monotonic() - t0
                self._stats["thread_cpu"] = time.thread_time() - cpu_thread0
                if self.cfg.idle_stop and self.clock() - self.last_used > self.cfg.idle_stop:
                    log.debug("capture idle for %.0f s, stopping", self.cfg.idle_stop)
                    break
                self._stop.wait(max(0.0, period - (time.monotonic() - t0)))
        finally:
            if not self._stop.is_set():
                threading.Thread(target=self.stop, daemon=True).start()

    # -- one tick ----------------------------------------------------------------

    def step(self) -> Frame | None:
        """Run one tick: thumbnail, gate, maybe a frame. Public for tests and probes."""
        self._stats["ticks"] += 1
        th: Thumb | None = self.backend.thumb()
        now = self.clock()
        self.last_tick = now
        d = self.gate.feed(th.grey, th.t) if th is not None else self.gate.tick(now)
        if d.kind is None:
            return None
        if d.kind == "heartbeat":
            return self._heartbeat(d, th, now)
        return self._keep(d, th, now)

    def _grab(self) -> Grab:
        t0 = time.monotonic()
        try:
            return self.backend.grab()
        finally:
            self._stats["grabs"] += 1
            self._stats["grab_wall"] += time.monotonic() - t0

    def _box(self, d: Decision, th: Thumb | None) -> tuple[int, int, int, int] | None:
        if d.box is None or th is None:
            return None
        h, w = th.grey.shape
        sm = self.backend.thumb_map(w, h)
        return sm.bbox_to_logical(d.box)

    def _keep(self, d: Decision, th: Thumb | None, now: float) -> Frame:
        grab = self._grab()
        self._seq += 1
        kind = "change" if d.kind == "change" else "first"
        frame = Frame.from_grab(grab, seq=self._seq, kind=kind, max_side=self.cfg.max_side,
                                quality=self.cfg.quality, box=self._box(d, th), received=now)
        if th is not None:
            # When the change was first seen; a streamed grab may hold even newer pixels.
            frame.t = th.t
        self._push(frame)
        if kind == "change":
            self._stats["changes"] += 1
            self._wake_all(frame)
            if self.on_change is not None:
                self.on_change(frame)
            if self.last_input is not None and frame.t > self.last_input and self._reacted_to != self.last_input:
                self._reacted_to = self.last_input
                if self.on_reaction is not None:
                    self.on_reaction(frame, self.last_input)
        return frame

    def _heartbeat(self, d: Decision, th: Thumb | None, now: float) -> Frame:
        prev = self.latest()
        self._stats["heartbeats"] += 1
        t = th.t if th is not None else now
        self._seq += 1
        if prev is not None and d.drift <= self.cfg.heartbeat_reuse:
            frame = prev.with_meta(seq=self._seq, t=t, kind="heartbeat", received=now)
        else:
            frame = Frame.from_grab(self._grab(), seq=self._seq, kind="heartbeat", max_side=self.cfg.max_side,
                                    quality=self.cfg.quality, received=now)
        self._push(frame)
        return frame

    def _push(self, frame: Frame) -> None:
        with self._lock:
            self._frames.append(frame)
            frames = list(self._frames)
        keep = max(0, self.cfg.keep_raw)
        for old in frames[: len(frames) - keep]:
            old.freeze()  # cheap when already encoded

    # -- queries -----------------------------------------------------------------

    def frames(self) -> list[Frame]:
        with self._lock:
            return list(self._frames)

    def latest(self) -> Frame | None:
        with self._lock:
            return self._frames[-1] if self._frames else None

    def latest_change_after(self, t: float) -> Frame | None:
        """Newest frame whose pixels changed and were captured after monotonic ``t``."""
        with self._lock:
            for f in reversed(self._frames):
                if f.kind == "change" and f.t > t:
                    return f
        return None

    def first_change_after(self, t: float) -> Frame | None:
        """Oldest such frame: when the screen *first* reacted (latency telemetry)."""
        with self._lock:
            for f in self._frames:
                if f.kind == "change" and f.t > t:
                    return f
        return None

    async def wait_change_after(self, t: float, timeout: float) -> Frame | None:
        """Wait up to ``timeout`` s for a change captured after ``t``; None if none came."""
        self.touch()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Frame | None] = loop.create_future()
        with self._lock:
            hit = self.latest_change_after(t)
            if hit is not None:
                return hit
            if not self.running:
                return None
            entry = (t, loop, fut)
            self._waiters.append(entry)
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            return None
        finally:
            with self._lock:
                if entry in self._waiters:
                    self._waiters.remove(entry)

    def _wake_all(self, frame: Frame | None) -> None:
        with self._lock:
            ready = [w for w in self._waiters if frame is None or frame.t > w[0]]
            for w in ready:
                self._waiters.remove(w)
        for _t, loop, fut in ready:
            def _set(f: asyncio.Future[Frame | None] = fut) -> None:
                if not f.done():
                    f.set_result(frame)
            try:
                loop.call_soon_threadsafe(_set)
            except RuntimeError:
                pass  # loop closed

    def snapshot(self, region: Rect | None = None) -> Grab | None:
        """Fresh full-resolution pixels of ``region`` (logical), or None if this backend cannot."""
        self.touch()
        if region is not None and not self.backend.covers(region):
            return None
        try:
            t0 = time.monotonic()
            grab = self.backend.grab(region, fresh=not self.backend.streaming)
            self._stats["grabs"] += 1
            self._stats["grab_wall"] += time.monotonic() - t0
            return grab
        except BackendError as e:
            log.debug("ring snapshot failed: %s", e)
            return None

    # -- numbers -------------------------------------------------------------------

    def _helper_cpu(self) -> float:
        return sum(_proc_cpu(pid) for pid in self.backend.child_pids())

    def stats(self) -> dict[str, Any]:
        """Counters plus CPU use of the loop (thread + helper/children) since start."""
        s: dict[str, Any] = {"backend": self.backend.name, "running": self.running, "fps": self.fps,
                             "frames": len(self._frames), **{k: round(v, 4) for k, v in self._stats.items()}}
        ticks = max(1.0, self._stats["ticks"])
        s["tick_ms"] = round(1000 * self._stats["tick_wall"] / ticks, 2)
        if self._stats["grabs"]:
            s["grab_ms"] = round(1000 * self._stats["grab_wall"] / self._stats["grabs"], 2)
        if self._cpu0 is not None:
            wall0, _, child0, helper0 = self._cpu0
            wall = max(1e-6, time.monotonic() - wall0)
            cpu = self._stats.get("thread_cpu", 0.0) + (_children_cpu() - child0) + (self._helper_cpu() - helper0)
            s["cpu_s"] = round(cpu, 3)
            s["cpu_percent"] = round(100 * cpu / wall, 2)
            s["cpu_ms_per_tick"] = round(1000 * cpu / ticks, 2)
        return s
