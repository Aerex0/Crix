"""Kill switch: Esc twice within a second stops everything.

"Everything" means: the agent turn is cancelled, pending confirmations are
answered "no", held mouse buttons are released, queued input is dropped
(the input guard refuses every op until the next user command) and a
``kill_switch`` event tells the overlay, the dispatcher and anyone else
listening. A user touching the mouse or keyboard while Incanta drives is the
gentler version, a *takeover*: the same stop, reported as ``takeover``.

Stop keys come from :mod:`incanta.input.stopkeys` (Hyprland binds over IPC,
the GlobalShortcuts portal, listen-only evdev). Drive mode is refused while
no stop key is bound (``killswitch.required``, default true).

Both flags clear on the next user command (a ``listening`` state or a final
transcript after Incanta went idle), or with :meth:`KillSwitch.reset`.

Runtimes call ``start(bus, on_stop=rt.interrupt)`` once; without it the switch
arms itself the first time drive mode needs it and cancels a running voice
runtime through its control socket (``incanta ptt cancel``).
"""

from __future__ import annotations

import asyncio
import atexit
import logging
import os
import threading
import time
from collections.abc import Callable
from typing import Any

from incanta.core import modes
from incanta.core.events import BUS, EventBus

log = logging.getLogger("incanta.killswitch")

DOUBLE_TAP_S = 1.0

StopHandler = Callable[[str, str], Any]  # (kind "kill"|"takeover", reason) -> None | awaitable


class DoubleTap:
    """Counts Escape presses: True on the second within ``window`` seconds."""

    def __init__(self, window: float = DOUBLE_TAP_S) -> None:
        self.window = window
        self._last: float | None = None

    def press(self, t: float) -> bool:
        if self._last is not None and 0 <= t - self._last <= self.window:
            self._last = None
            return True
        self._last = t
        return False


# ---------------------------------------------------------------------------
# Thread-safe event emission
# ---------------------------------------------------------------------------

_loop: asyncio.AbstractEventLoop | None = None


def remember_loop(loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Note the event loop so threads (stop keys, pollers, input workers) can reach the bus safely."""
    global _loop
    if loop is None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
    _loop = loop


def call_in_loop(fn: Callable[..., Any], *args: Any, **kw: Any) -> None:
    """Run ``fn`` on the remembered loop's thread (directly when already there or no loop is known)."""
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    loop = _loop
    if loop is None or running is loop or loop.is_closed() or not loop.is_running():
        fn(*args, **kw)
        return
    loop.call_soon_threadsafe(lambda: fn(*args, **kw))


def emit_threadsafe(bus: EventBus, kind: str, **data: Any) -> None:
    call_in_loop(bus.emit, kind, **data)


# ---------------------------------------------------------------------------
# The switch
# ---------------------------------------------------------------------------


def _cfg(key: str, default: Any) -> Any:
    try:
        from incanta.config import get_config

        return get_config().get(key, default)
    except Exception:  # noqa: BLE001
        return default


def _real_backends_allowed() -> bool:
    # The test suite must never bind keys on the developer's live compositor.
    return "PYTEST_CURRENT_TEST" not in os.environ or os.environ.get("INCANTA_TEST_STOPKEYS") == "1"


class KillSwitch:
    def __init__(self, backends: list[Any] | None = None, *, bus: EventBus | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._backends = backends
        self.bus = bus or BUS
        self.clock = clock
        self.tap = DoubleTap(float(_cfg("killswitch.window_s", DOUBLE_TAP_S)))
        self.armed_by: str | None = None
        self.how = ""
        self.why_not = "not started"
        self.stopped = False
        self.paused = False
        self.reason = ""
        self._tried = False
        self._idle_since_stop = False
        self._handlers: list[StopHandler] = []
        self._releasers: list[Callable[[], None]] = []
        self._unsub: Callable[[], None] | None = None
        self._lock = threading.Lock()

    # -- arming ------------------------------------------------------------
    @property
    def armed(self) -> bool:
        return self.armed_by is not None

    def status(self) -> tuple[bool, str]:
        """(bound, how-or-why) for :func:`incanta.core.modes.stop_key_status`. Arms lazily."""
        if not self.armed and not self._tried:
            self.arm()
        return (True, self.how) if self.armed else (False, self.why_not)

    def arm(self) -> bool:
        """Try each backend in order; the first that binds wins."""
        with self._lock:
            if self.armed:
                return True
            self._tried = True
            backends = self._backends
            if backends is None:
                if not _real_backends_allowed():
                    self.why_not = "stop keys are disabled under tests"
                    return False
                from incanta.input.stopkeys import default_backends

                backends = default_backends()
            errors = []
            for b in backends:
                try:
                    how = b.arm(self.on_signal)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{b.name}: {exc}")
                    continue
                self.armed_by, self.how, self._active = b.name, how, b
                log.info("stop key bound: %s", how)
                self._subscribe()
                atexit.register(self.disarm)
                return True
            self.why_not = "; ".join(errors) or "no stop key backend"
            log.warning("no stop key could be bound: %s", self.why_not)
            return False

    def disarm(self) -> None:
        with self._lock:
            active = getattr(self, "_active", None)
            if active is not None:
                try:
                    active.disarm()
                except Exception:  # noqa: BLE001
                    log.debug("disarm failed", exc_info=True)
            self._active = None
            self.armed_by = None
            self._tried = False
            if self._unsub is not None:
                self._unsub()
                self._unsub = None

    def add_handler(self, fn: StopHandler) -> Callable[[], None]:
        """``fn(kind, reason)`` runs on every kill or takeover (cancel the turn, clear a queue)."""
        self._handlers.append(fn)
        return lambda: self._handlers.remove(fn) if fn in self._handlers else None

    def add_releaser(self, fn: Callable[[], None]) -> None:
        """``fn()`` releases held keys/buttons; runs first, on the signalling thread."""
        if fn not in self._releasers:
            self._releasers.append(fn)

    # -- signals -----------------------------------------------------------
    def on_signal(self, sig: str) -> None:
        """From a stop-key backend: "esc" (one press), "stop" (chord), "lost" (backend died)."""
        if sig == "esc":
            if _injected_escape():
                return  # our own Escape went through the compositor's bind
            if self.tap.press(self.clock()):
                self.trigger("Esc pressed twice")
        elif sig == "stop":
            self.trigger("stop key")
        elif sig == "lost":
            self.armed_by = None
            self.why_not = "the stop key backend went away"
            self.trigger("stop key lost")

    def on_user_event(self, ev: Any, busy: bool, detector: Any) -> None:
        """Feed a takeover source's event (evdev, cursor poller) through ``detector``."""
        decision = detector.observe(ev, busy)
        if decision == "esc":
            self.on_signal("esc")
        elif decision == "pause":
            self.takeover(f"user {ev.kind}")

    def trigger(self, reason: str) -> None:
        self._stop("kill", reason)

    def takeover(self, reason: str) -> None:
        if self.stopped or self.paused:
            return
        self._stop("takeover", reason)

    def _stop(self, kind: str, reason: str) -> None:
        if kind == "kill":
            self.stopped = True
        else:
            self.paused = True
        self.reason = reason
        self._idle_since_stop = False
        self._subscribe()
        for release in list(self._releasers):
            try:
                release()
            except Exception:  # noqa: BLE001
                log.exception("release failed")
        log.warning("%s: %s", kind, reason)
        call_in_loop(self._after_stop, kind, reason)

    def _after_stop(self, kind: str, reason: str) -> None:
        """On the loop thread: confirmations, events, handlers."""
        try:
            from incanta.core.confirm import BROKER

            BROKER.cancel_all()
        except Exception:  # noqa: BLE001
            pass
        self.bus.emit("kill_switch" if kind == "kill" else "takeover", reason=reason, t=time.monotonic())
        self.bus.emit("companion", state="paused", label="Stopped" if kind == "kill" else "Paused: you took over")
        handlers = list(self._handlers)
        if not handlers:
            threading.Thread(target=_cancel_runtime, daemon=True).start()
        for fn in handlers:
            try:
                res = fn(kind, reason)
                if asyncio.iscoroutine(res):
                    try:
                        asyncio.get_running_loop().create_task(res)
                    except RuntimeError:
                        res.close()
            except Exception:  # noqa: BLE001
                log.exception("stop handler failed")

    def reset(self) -> None:
        if self.stopped or self.paused:
            self.bus.emit("companion", state="idle")
        self.stopped = self.paused = False
        self.reason = ""

    def blocked_reason(self) -> str:
        if self.stopped:
            return f"stopped by the user ({self.reason}); waiting for the next command"
        if self.paused:
            return f"paused: the user took over ({self.reason}); say 'continue' to resume"
        return ""

    # -- auto reset on the next command --------------------------------------
    def _subscribe(self) -> None:
        if self._unsub is None:
            self._unsub = self.bus.subscribe(self._on_bus, {"state", "transcript"})

    def _on_bus(self, ev: Any) -> None:
        if not (self.stopped or self.paused):
            return
        data = ev.data
        if ev.kind == "state":
            state = data.get("state")
            if state == "idle":
                self._idle_since_stop = True
            elif state == "listening" or (state == "thinking" and self._idle_since_stop):
                self.reset()
        elif ev.kind == "transcript" and data.get("final") and self._idle_since_stop:
            self.reset()


def _injected_escape() -> bool:
    try:
        from incanta.input.takeover import LEDGER
    except Exception:  # noqa: BLE001
        return False
    return LEDGER.injected_escape()


def _cancel_runtime() -> None:
    """No in-process handler: ask a running voice runtime to cancel through its socket."""
    try:
        from incanta.voice.ptt import send, socket_path

        if socket_path().exists():
            send("cancel", timeout=1.0)
    except Exception as exc:  # noqa: BLE001
        log.debug("runtime cancel failed: %s", exc)


_switch: KillSwitch | None = None


def get_killswitch() -> KillSwitch:
    global _switch
    if _switch is None:
        _switch = KillSwitch()
    return _switch


def use_killswitch(switch: KillSwitch | None) -> None:
    """Swap the process-wide switch (tests, embedding)."""
    global _switch
    _switch = switch


def blocked_reason() -> str:
    """Why acting is blocked right now (kill or takeover), or ""."""
    sw = _switch
    return sw.blocked_reason() if sw is not None else ""


def start(bus: EventBus | None = None, on_stop: Callable[..., Any] | None = None) -> KillSwitch:
    """Arm the stop keys at runtime start. ``on_stop`` is e.g. ``VoiceRuntime.interrupt``."""
    sw = get_killswitch()
    if bus is not None:
        sw.bus = bus
    remember_loop()
    if on_stop is not None:
        sw.add_handler(lambda _kind, _reason: on_stop())
    sw.arm()
    sw._subscribe()
    return sw


def _probe() -> tuple[bool, str]:
    if not bool(_cfg("killswitch.enabled", True)):
        return False, "the kill switch is turned off (killswitch.enabled = false)"
    return get_killswitch().status()


modes.set_stop_key_probe(_probe)
