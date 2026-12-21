"""One frame ring per process: lazy start, idle stop, input tracking.

``get_ring(ctx)`` is the entry point. The first call of a UI task starts the
best backend available (stream if granted, else grim / X11 polling); calls
keep it alive; after ``capture.idle_stop`` seconds without use the loop stops
itself and the next call starts it again. A backend that fails is not retried
for ``capture.retry_after`` seconds, so a broken setup costs one attempt, not
one per step.

The ring listens for ``input_posted`` events on the bus so it knows when the
last input happened, and emits ``screen_reacted`` (on the caller's event loop,
never from the capture thread) for the first change after each input.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from typing import Any

from incanta.perception.capture.backends import Backend, BackendError, GrimBackend, X11Backend, candidates
from incanta.perception.capture.gate import GateConfig
from incanta.perception.capture.portal import PortalBackend, TokenStore
from incanta.perception.capture.ring import FrameRing, RingConfig

log = logging.getLogger("incanta.perception.capture")

_RING: FrameRing | None = None
_LOCK = threading.Lock()
_FAILED_AT: float | None = None
_UNSUB: Any = None
_LAST_TURN: dict[str, Any] = {}


def cfg(key: str, default: Any) -> Any:
    try:
        from incanta.config import get_config

        return get_config().get(key, default)
    except Exception:  # noqa: BLE001
        return default


def portal_ready(tokens: TokenStore | None = None) -> bool:
    """Whether the stream may start without showing a dialog."""
    mode = str(cfg("capture.portal", "auto")).lower()
    if mode == "never" or not os.environ.get("WAYLAND_DISPLAY"):
        return False
    if mode == "always":
        return True
    return (tokens or TokenStore()).load() is not None


def make_backend(name: str, *, interactive: bool = False) -> Backend:
    width = int(cfg("capture.thumb_width", 320))
    if name == "portal":
        return PortalBackend(thumb_width=width, fps=float(cfg("capture.fps", 4.0)), interactive=interactive,
                             python=str(cfg("capture.python", "") or ""))
    if name == "grim":
        return GrimBackend(thumb_width=width, logical=bool(cfg("perception.capture.logical", True)))
    if name == "x11":
        return X11Backend(thumb_width=width)
    raise BackendError(f"unknown capture backend {name!r}")


def ring_config(backend: Backend) -> RingConfig:
    fps_key = "capture.fps" if backend.streaming else "capture.poll_fps"
    return RingConfig(
        fps=float(cfg(fps_key, backend.default_fps)),
        size=int(cfg("capture.ring_size", 8)),
        idle_stop=float(cfg("capture.idle_stop", 30.0)),
        max_side=int(cfg("capture.max_side", 1280)),
        quality=int(cfg("capture.jpeg_quality", 70)),
    )


def build_ring(backend: Backend) -> FrameRing:
    return FrameRing(backend, GateConfig.from_config(cfg), ring_config(backend))


def current_ring() -> FrameRing | None:
    """The running ring, without starting one."""
    ring = _RING
    return ring if ring is not None and ring.running else None


def _bus(ctx: Any) -> Any:
    bus = getattr(ctx, "bus", None)
    if bus is None:
        from incanta.core.events import BUS

        bus = BUS
    return bus


def _wire(ring: FrameRing, ctx: Any, loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Connect the ring to the event bus: inputs in, reactions out."""
    global _UNSUB
    bus = _bus(ctx)
    if loop is None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

    def on_input(ev: Any) -> None:
        t = ev.data.get("t")
        _LAST_TURN["turn_id"] = ev.data.get("turn_id")
        r = _RING
        if r is not None:
            r.note_input(float(t) if t is not None else time.monotonic())

    if _UNSUB is not None:
        _UNSUB()
    _UNSUB = bus.subscribe(on_input, {"input_posted"})

    def on_reaction(frame: Any, input_t: float) -> None:
        if loop is None or loop.is_closed():
            return
        data = {"t": frame.t, "input_t": input_t, "latency_ms": round(1000 * (frame.t - input_t)),
                "box": frame.box, "seq": frame.seq, "source": "capture"}
        if _LAST_TURN.get("turn_id") is not None:
            data["turn_id"] = _LAST_TURN["turn_id"]
        try:
            loop.call_soon_threadsafe(lambda: bus.emit("screen_reacted", **data))
        except RuntimeError:
            pass

    ring.on_reaction = on_reaction


def _forget(ring: FrameRing) -> None:
    global _RING
    with _LOCK:
        if _RING is ring:
            _RING = None


def get_ring(ctx: Any = None, start: bool = True, loop: asyncio.AbstractEventLoop | None = None) -> FrameRing | None:
    """The process's frame ring, started on first use; None when capture is unavailable.

    ``loop`` is where ``screen_reacted`` events are emitted; by default the
    running loop of the caller (pass it explicitly from a worker thread).
    """
    global _RING, _FAILED_AT
    ring = current_ring()
    if ring is not None:
        ring.touch()
        return ring
    if not start or not cfg("capture.enabled", True):
        return None
    with _LOCK:
        ring = current_ring()
        if ring is not None:
            return ring
        retry = float(cfg("capture.retry_after", 60.0))
        if _FAILED_AT is not None and time.monotonic() - _FAILED_AT < retry:
            return None
        errors = []
        for name in candidates(str(cfg("capture.backend", "auto")), portal_ready()):
            try:
                backend = make_backend(name)
                ring = build_ring(backend).start()
            except Exception as e:  # noqa: BLE001
                errors.append(f"{name}: {e}")
                continue
            ring.on_stop = _forget
            _wire(ring, ctx, loop)
            _RING, _FAILED_AT = ring, None
            log.info("screen capture: %s at %.1f fps", backend.name, ring.fps)
            return ring
        _FAILED_AT = time.monotonic()
        log.info("screen capture unavailable: %s", "; ".join(errors) or "no backend for this session")
        return None


def stop_ring() -> None:
    global _RING, _FAILED_AT, _UNSUB
    with _LOCK:
        ring, _RING = _RING, None
        _FAILED_AT = None
    if ring is not None:
        ring.on_stop = None
        ring.stop()
    if _UNSUB is not None:
        _UNSUB()
        _UNSUB = None


def set_ring(ring: FrameRing | None) -> None:
    """Install a ring (tests, or a runtime that built its own)."""
    global _RING, _FAILED_AT
    with _LOCK:
        _RING, _FAILED_AT = ring, None
    if ring is not None:
        ring.on_stop = _forget
