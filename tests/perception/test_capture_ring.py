from __future__ import annotations

import asyncio
import threading
import time

import pytest
from PIL import ImageDraw

from capture_fakes import ScreenBackend, desktop, type_char
from incanta.perception.capture.gate import ChangeGate, GateConfig
from incanta.perception.capture.frame import image_thumb
from incanta.perception.capture.ring import FrameRing, RingConfig


class Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


def make(streaming: bool = False, **cfg):
    clock = Clock()
    backend = ScreenBackend(streaming=streaming)
    backend.now = clock.t
    ring = FrameRing(backend, GateConfig(heartbeat=2.0), RingConfig(**{"idle_stop": 0, **cfg}), clock=clock)
    return ring, backend, clock


def advance(backend: ScreenBackend, clock: Clock, dt: float = 0.25) -> None:
    clock.t += dt
    backend.now = clock.t


def test_first_change_and_mapping_of_the_change_box():
    ring, b, clock = make()
    first = ring.step()
    assert first.kind == "first" and ring.latest() is first
    advance(b, clock)
    assert ring.step() is None                    # nothing changed
    advance(b, clock)
    b.show(type_char(b.screen, 900, 500))
    f = ring.step()
    assert f.kind == "change" and f.t == clock.t
    x, y, w, h = f.box                            # logical screen px
    assert x <= 900 < x + w and y <= 500 < y + h
    assert ring.latest_change_after(clock.t - 0.1) is f
    assert ring.latest_change_after(clock.t) is None
    assert ring.first_change_after(0) is f


def test_heartbeat_reuses_pixels_when_nothing_moved():
    ring, b, clock = make(streaming=True)
    ring.step()
    grabs = b.grabs
    for _ in range(9):                            # 2.25 s of a static, undamaged screen
        advance(b, clock)
        f = ring.step()
    beats = [x for x in ring.frames() if x.kind == "heartbeat"]
    assert len(beats) == 1 and b.grabs == grabs
    assert beats[0].t > ring.frames()[0].t
    assert ring.latest_change_after(0) is None    # heartbeats are not changes
    del f


def test_ring_keeps_eight_and_encodes_older_frames():
    ring, b, clock = make()
    ring.step()
    for i in range(12):
        advance(b, clock)
        img = b.screen.copy()
        ImageDraw.Draw(img).rectangle((50 + i * 120, 600, 150 + i * 120, 700), fill=(0, 0, 0))
        b.show(img)
        ring.step()
    frames = ring.frames()
    assert len(frames) == 8
    assert all(f._source is None and f._jpeg for f in frames[:-2])
    assert all(f._source is not None for f in frames[-2:])
    assert [f.seq for f in frames] == sorted(f.seq for f in frames)


def test_reaction_callback_fires_once_per_input():
    ring, b, clock = make()
    seen = []
    ring.on_reaction = lambda frame, t_in: seen.append((frame.seq, t_in))
    ring.step()
    advance(b, clock)
    ring.note_input(clock.t)
    advance(b, clock)
    b.show(type_char(b.screen, 300, 300))
    ring.step()
    advance(b, clock)
    b.show(type_char(b.screen, 600, 300))
    ring.step()
    assert len(seen) == 1 and seen[0][1] == pytest.approx(100.25)


def test_blinking_caret_goes_quiet_and_a_real_change_still_counts():
    g = ChangeGate()
    on = type_char(desktop(), 400, 400)
    off = desktop()
    t, kinds = 0.0, []
    g.feed(image_thumb(off), t)
    for i in range(16):                           # blink every other tick
        t += 0.25
        kinds.append(g.feed(image_thumb(on if (i // 2) % 2 == 0 else off), t).kind)
    assert "change" not in kinds[8:]
    t += 0.25
    shown = on if (16 // 2) % 2 == 0 else off
    assert g.feed(image_thumb(type_char(shown, 1500, 800)), t).kind == "change"


async def test_wait_change_after_wakes_from_the_capture_thread():
    ring, b, clock = make()
    ring.step()
    ring._thread = threading.current_thread()     # pretend running (no real loop thread)
    ring._stop.clear()
    t_input = clock.t

    def later():
        time.sleep(0.05)
        advance(b, clock)
        b.show(type_char(b.screen, 1000, 200))
        ring.step()

    threading.Thread(target=later).start()
    frame = await ring.wait_change_after(t_input, timeout=2.0)
    assert frame is not None and frame.kind == "change" and frame.t > t_input
    # Already there: answered at once. Nothing newer: times out quietly.
    assert await ring.wait_change_after(t_input, 0.01) is frame
    assert await ring.wait_change_after(clock.t, 0.05) is None


async def test_wait_returns_none_when_not_running():
    ring, _b, _clock = make()
    assert await ring.wait_change_after(0.0, 1.0) is None


def test_thread_loop_runs_measures_and_idle_stops():
    backend = ScreenBackend()
    ring = FrameRing(backend, GateConfig(), RingConfig(fps=20, idle_stop=0.3))
    stopped = threading.Event()
    ring.on_stop = lambda r: stopped.set()
    ring.start()
    assert backend.started and ring.running
    time.sleep(0.15)
    s = ring.stats()
    assert s["ticks"] >= 1 and s["backend"] == "fake" and "cpu_percent" in s and "tick_ms" in s
    assert stopped.wait(3.0)
    assert not ring.running and backend.stopped


def test_snapshot_crops_and_respects_coverage():
    from incanta.perception.screen import Rect

    ring, b, _ = make()
    g = ring.snapshot(Rect(100, 50, 400, 300))
    assert g.image.size == (400, 300) and g.smap.to_logical(0, 0) == (100, 50)
    assert ring.snapshot(Rect(5000, 0, 10, 10)) is None


def test_backend_errors_stop_the_loop_after_a_few():
    class Broken(ScreenBackend):
        def thumb(self):
            raise RuntimeError("compositor said no")

    ring = FrameRing(Broken(), GateConfig(), RingConfig(fps=50, idle_stop=0, max_errors=3))
    stopped = threading.Event()
    ring.on_stop = lambda r: stopped.set()
    ring.start()
    assert stopped.wait(3.0)
    assert ring.stats()["errors"] >= 3


def test_waiters_survive_closed_loops():
    ring, b, clock = make()
    loop = asyncio.new_event_loop()
    fut = loop.create_future()
    ring._waiters.append((0.0, loop, fut))
    loop.close()
    ring._wake_all(None)   # must not raise
