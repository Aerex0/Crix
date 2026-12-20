"""The input guard: every injected key and click goes through here.

``get_input()`` wraps the chosen backend in :class:`GuardedInput`, which

  * refuses to post while the kill switch has fired or the user has taken over
    (and stops a glide or drag half-way when that happens);
  * records each op in the injection ledger, so takeover detection and the Esc
    bind ignore our own input;
  * tells the companion cursor where the next action lands (``companion_move``)
    and gives it ``companion.lead_ms`` to get there before acting;
  * places the pointer by teleport or by a short eased glide
    (``input.pointer.motion``), through the compositor's exact warp when it has one;
  * keeps held mouse buttons so a kill can release them;
  * reports ``input_posted`` with a monotonic timestamp for latency telemetry;
  * watches for takeover while driving (cursor polling on Hyprland, evdev when
    readable) from the first op of a turn until Incanta goes idle.

Modes are *not* enforced here: dictation and macros also type through this
layer. Acting tools ask :func:`incanta.core.modes.authorize` first.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, Literal

from incanta.input.base import Button, InputBackend
from incanta.input.keys import InputError
from incanta.input.pointer import GlideSettings, glide, glide_settings, motion_mode
from incanta.input.takeover import LEDGER, CursorPoller, InjectionLedger, TakeoverDetector, UserEvent

log = logging.getLogger("incanta.input.guard")


def _cfg(key: str, default: Any) -> Any:
    try:
        from incanta.config import get_config

        return get_config().get(key, default)
    except Exception:  # noqa: BLE001
        return default


def _switch() -> Any:
    from incanta.core.killswitch import get_killswitch

    return get_killswitch()


def _emit(kind: str, **data: Any) -> None:
    try:
        from incanta.core.events import BUS
        from incanta.core.killswitch import emit_threadsafe

        emit_threadsafe(BUS, kind, **data)
    except Exception:  # noqa: BLE001
        log.debug("emit %s failed", kind, exc_info=True)


def _is_escape(combo: str) -> bool:
    return any(part.strip().lower() in ("esc", "escape") for part in combo.replace(" ", "+").split("+"))


class TakeoverWatch:
    """Starts the takeover sources while a turn is acting, stops them when idle."""

    def __init__(self, ledger: InjectionLedger, switch: Callable[[], Any] = _switch,
                 read_pos: Callable[[], tuple[int, int]] | None = None, idle_after: float = 30.0) -> None:
        self.ledger = ledger
        self.switch = switch
        self.read_pos = read_pos
        self.idle_after = idle_after
        self.detector = TakeoverDetector(ledger)
        self.busy = False
        self._last_op = 0.0
        self._poller: CursorPoller | None = None
        self._evdev: Any = None
        self._unsub: Callable[[], None] | None = None

    def on_event(self, ev: UserEvent) -> None:
        if self.busy and time.monotonic() - self._last_op > self.idle_after:
            self.disengage()
        self.switch().on_user_event(ev, self.busy, self.detector)

    def engage(self) -> None:
        self._last_op = time.monotonic()
        if self.busy:
            return
        self.busy = True
        if not bool(_cfg("killswitch.takeover", True)):
            return
        self._subscribe_idle()
        if self._start_evdev():
            return
        if self.read_pos is not None:
            if self._poller is None:
                self._poller = CursorPoller(self.read_pos, self.on_event, self.ledger)
            self._poller.start()

    def disengage(self) -> None:
        self.busy = False
        if self._poller is not None:
            self._poller.stop()

    def _start_evdev(self) -> bool:
        if self._evdev is not None:
            return True
        try:
            from incanta.input.evdev import EvdevListener, readable_devices

            devices = [d for d in readable_devices() if d.pointer or d.keyboard]
            if not devices:
                return False
            listener = EvdevListener(devices, self.on_event)
            if listener.start():
                self._evdev = listener
                return True
        except Exception:  # noqa: BLE001
            log.debug("evdev takeover unavailable", exc_info=True)
        return False

    def _subscribe_idle(self) -> None:
        if self._unsub is not None:
            return
        try:
            from incanta.core.events import BUS

            self._unsub = BUS.subscribe(lambda ev: self.disengage() if ev.data.get("state") == "idle" else None,
                                        {"state"})
        except Exception:  # noqa: BLE001
            pass


class GuardedInput(InputBackend):
    """Wraps a real backend; see the module docstring."""

    def __init__(self, inner: InputBackend, *, warp: Callable[[int, int], None] | None = None,
                 read_pos: Callable[[], tuple[int, int]] | None = None, ledger: InjectionLedger | None = None,
                 switch: Callable[[], Any] = _switch, emit: Callable[..., None] = _emit,
                 motion: str | None = None, glide: GlideSettings | None = None, lead_ms: int | None = None,
                 sleep: Callable[[float], None] = time.sleep, watch: TakeoverWatch | None = None) -> None:
        self.inner = inner
        self.warp = warp
        self.read_pos = read_pos
        self.ledger = ledger or LEDGER
        self.switch = switch
        self.emit = emit
        self.motion = motion or motion_mode()
        self.glide_settings = glide or glide_settings()
        self.lead_ms = int(_cfg("companion.lead_ms", 90)) if lead_ms is None else int(lead_ms)
        self.sleep = sleep
        self.watch = watch if watch is not None else TakeoverWatch(self.ledger, switch, read_pos)
        self.pos: tuple[int, int] | None = None
        self.held: set[str] = set()
        self._lock = threading.RLock()
        try:
            switch().add_releaser(self.release_all)
        except Exception:  # noqa: BLE001
            log.debug("kill switch not reachable; held buttons won't auto-release", exc_info=True)

    @property
    def name(self) -> str:  # type: ignore[override]
        return self.inner.name

    @classmethod
    def available(cls) -> bool:
        return True

    def __getattr__(self, item: str) -> Any:
        # Backend extras (mouse_down/up on ydotool, paste hooks) pass straight through.
        inner = self.__dict__.get("inner")
        if inner is None:
            raise AttributeError(item)
        return getattr(inner, item)

    # -- checks and bookkeeping ----------------------------------------------
    def _blocked(self) -> str:
        try:
            return self.switch().blocked_reason()
        except Exception:  # noqa: BLE001
            return ""

    def _check(self) -> None:
        reason = self._blocked()
        if reason:
            raise InputError(reason)

    @contextmanager
    def _posting(self, op: str, target: tuple[int, int] | None = None, **info: Any) -> Iterator[None]:
        self._check()
        self.watch.engage()
        self.ledger.begin(target)
        try:
            yield
        finally:
            self.ledger.end()
        self.emit("input_posted", op=op, t=time.monotonic(), backend=self.name, **info)

    def _companion(self, x: int, y: int, action: str) -> None:
        self.emit("companion_move", x=int(x), y=int(y), action=action, t=time.monotonic())
        if self.lead_ms > 0:
            self.sleep(self.lead_ms / 1000)

    def _current_pos(self) -> tuple[int, int] | None:
        if self.read_pos is not None:
            try:
                return self.read_pos()
            except Exception:  # noqa: BLE001
                pass
        return self.pos

    def _place(self, x: int, y: int) -> None:
        """Put the pointer on (x, y): teleport, or glide when configured and an exact warp exists."""
        if self.motion == "glide" and self.warp is not None:
            glide(self.warp, self._current_pos(), (x, y), self.glide_settings, sleep=self.sleep,
                  should_stop=lambda: bool(self._blocked()))
            self._check()  # a kill mid-glide must not be followed by the click
        elif self.warp is not None:
            self.warp(int(x), int(y))
        else:
            self.inner.move(int(x), int(y))
        self.pos = (int(x), int(y))

    # -- InputBackend ------------------------------------------------------------
    def type_text(self, text: str) -> None:
        with self._posting("type", chars=len(text)):
            self.inner.type_text(text)

    def key(self, combo: str) -> None:
        esc = _is_escape(combo)
        if esc:
            self.ledger.begin_escape()
        try:
            with self._posting("key", combo=combo):
                self.inner.key(combo)
        finally:
            if esc:
                self.ledger.end_escape()

    def move(self, x: int, y: int) -> None:
        self._check()
        self._companion(x, y, "move")
        with self._posting("move", (x, y), x=int(x), y=int(y)):
            self._place(x, y)

    def click(self, x: int | None = None, y: int | None = None, button: Button = "left", count: int = 1) -> None:
        self._check()
        if x is None or y is None:
            with self._posting("click", button=button, count=count):
                self.inner.click(None, None, button, count)
            return
        self._companion(x, y, "click" if button == "left" else f"{button} click")
        with self._posting("click", (x, y), x=int(x), y=int(y), button=button, count=count):
            self._place(x, y)
            self.inner.click(None, None, button, count)

    def scroll(self, direction: Literal["up", "down", "left", "right"], amount: int = 3) -> None:
        with self._posting("scroll", direction=direction, amount=amount):
            self.inner.scroll(direction, amount)

    def drag(self, x1: int, y1: int, x2: int, y2: int) -> None:
        self._check()
        self._companion(x1, y1, "drag")
        with self._posting("drag", (x2, y2), x=int(x2), y=int(y2)):
            self.held.add("left")
            try:
                self.inner.drag(x1, y1, x2, y2)
            finally:
                self.held.discard("left")
        self.pos = (int(x2), int(y2))

    def mouse_down(self, button: Button = "left") -> None:
        with self._posting("mouse_down", button=button):
            self.inner.mouse_down(button)  # type: ignore[attr-defined]
            self.held.add(button)

    def mouse_up(self, button: Button = "left") -> None:
        try:
            self.inner.mouse_up(button)  # type: ignore[attr-defined]
        finally:
            self.held.discard(button)

    def release_all(self) -> None:
        """Release held buttons (kill switch / takeover). Never refused."""
        for button in list(self.held):
            try:
                self.inner.mouse_up(button)  # type: ignore[attr-defined]
            except Exception as exc:  # noqa: BLE001
                log.debug("release %s failed: %s", button, exc)
            self.held.discard(button)
