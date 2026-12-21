"""Takeover detection: the user touching the mouse or keyboard pauses drive mode.

Sources feed :class:`UserEvent` values into a :class:`TakeoverDetector`:

  * evdev (``incanta.input.evdev``), when ``/dev/input`` is readable: every key,
    button, wheel and motion, from real devices only (virtual devices such as
    ``ydotoold virtual device`` are skipped, so our own clicks never count);
  * Hyprland cursor polling (:class:`CursorPoller`): one ~0.3 ms IPC request
    every 50 ms while the agent is busy; a cursor that moved without us is the
    user.

Our own input is told apart by the :class:`InjectionLedger`: the input guard
marks every op it posts (time window + pointer target), and events inside that
window or landing on our target are ignored. A short jitter (one stray motion,
a touchpad brush) never pauses: it takes 3 motion events in 250 ms, or 24 px of
travel, or any key, button or wheel.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

log = logging.getLogger("incanta.input.takeover")

EventKind = Literal["key", "esc", "button", "scroll", "motion"]
Decision = Literal["ignore", "pause", "esc"]


@dataclass(frozen=True)
class UserEvent:
    kind: EventKind
    t: float
    # True when the source already knows the event is ours (virtual device, ledger).
    injected: bool = False
    # Pointer travel for motion events, in px (0 when unknown).
    distance: float = 0.0


class InjectionLedger:
    """Remembers when and where we posted input, so the detector can skip it."""

    def __init__(self, grace: float = 0.15, tolerance_px: int = 3) -> None:
        self.grace = grace
        self.tolerance = tolerance_px
        self._lock = threading.Lock()
        self._active = 0
        self._last_end = -math.inf
        self._escape_until = -math.inf
        self._escape_active = 0
        self.target: tuple[int, int] | None = None

    def begin(self, target: tuple[int, int] | None = None) -> None:
        with self._lock:
            self._active += 1
            if target is not None:
                self.target = (int(target[0]), int(target[1]))

    def end(self, now: float | None = None) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)
            self._last_end = time.monotonic() if now is None else now

    def busy(self, now: float | None = None) -> bool:
        """True while posting, and for ``grace`` seconds after."""
        now = time.monotonic() if now is None else now
        with self._lock:
            return self._active > 0 or now - self._last_end <= self.grace

    def begin_escape(self) -> None:
        """We are about to inject Escape: the compositor's Esc bind will see it too."""
        with self._lock:
            self._escape_active += 1

    def end_escape(self, now: float | None = None) -> None:
        with self._lock:
            self._escape_active = max(0, self._escape_active - 1)
            self._escape_until = (time.monotonic() if now is None else now) + self.grace

    def injected_escape(self, now: float | None = None) -> bool:
        """Was an Escape press at ``now`` ours?"""
        now = time.monotonic() if now is None else now
        with self._lock:
            return self._escape_active > 0 or now <= self._escape_until

    def is_our_position(self, pos: tuple[int, int]) -> bool:
        tgt = self.target
        return tgt is not None and abs(pos[0] - tgt[0]) <= self.tolerance and abs(pos[1] - tgt[1]) <= self.tolerance


class TakeoverDetector:
    """Decides whether a user event means "the user took over"."""

    def __init__(self, ledger: InjectionLedger | None = None, *, moves: int = 3, window: float = 0.25,
                 travel_px: float = 24.0) -> None:
        self.ledger = ledger
        self.moves_needed = moves
        self.window = window
        self.travel_px = travel_px
        self._moves: deque[tuple[float, float]] = deque()

    def observe(self, ev: UserEvent, busy: bool) -> Decision:
        """``busy``: the agent is acting right now (a turn is running in drive mode).

        Escape is reported as ``esc`` whatever the state (the kill switch counts
        presses); everything else only matters while busy.
        """
        if ev.injected or (self.ledger is not None and ev.kind != "esc" and self.ledger.busy(ev.t)):
            return "ignore"
        if ev.kind == "esc":
            return "esc"
        if not busy:
            self._moves.clear()
            return "ignore"
        if ev.kind in ("key", "button", "scroll"):
            return "pause"
        self._moves.append((ev.t, ev.distance))
        while self._moves and ev.t - self._moves[0][0] > self.window:
            self._moves.popleft()
        travel = sum(d for _, d in self._moves)
        if len(self._moves) >= self.moves_needed or travel >= self.travel_px:
            self._moves.clear()
            return "pause"
        return "ignore"


class CursorPoller:
    """Polls the compositor's cursor position and reports moves we didn't make.

    ``read_pos`` is e.g. ``HyprlandAdapter.cursor_position``. The poller only
    runs between :meth:`start` and :meth:`stop` (the guard starts it with the
    first drive-mode op of a turn), so an idle Incanta costs nothing.
    """

    def __init__(self, read_pos: Callable[[], tuple[int, int]], on_event: Callable[[UserEvent], None],
                 ledger: InjectionLedger | None = None, interval: float = 0.05) -> None:
        self.read_pos = read_pos
        self.on_event = on_event
        self.ledger = ledger
        self.interval = interval
        self._last: tuple[int, int] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._last = None
        self._thread = threading.Thread(target=self._run, name="incanta-cursor-poll", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def poll_once(self, now: float | None = None) -> UserEvent | None:
        """One sample. Returns the event it reported, if any (also for tests)."""
        now = time.monotonic() if now is None else now
        try:
            pos = self.read_pos()
        except Exception as exc:  # noqa: BLE001
            log.debug("cursor poll failed: %s", exc)
            return None
        last, self._last = self._last, pos
        if last is None or pos == last:
            return None
        ours = self.ledger is not None and (self.ledger.busy(now) or self.ledger.is_our_position(pos))
        ev = UserEvent("motion", now, injected=ours, distance=math.hypot(pos[0] - last[0], pos[1] - last[1]))
        self.on_event(ev)
        return ev

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            self.poll_once()


# Shared by the input guard (writer) and the kill switch / takeover sources (readers).
LEDGER = InjectionLedger()
