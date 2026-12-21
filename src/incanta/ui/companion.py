"""Companion cursor model: geometry, animation and state, with no GUI imports.

The overlay (``overlay_app.py``, system Python + GTK) draws what this model
says; keeping the maths here lets it be tested headlessly and reused by any
other front end. Stdlib only, because the overlay process can't import
Incanta's dependencies.

Events it understands (see ``incanta.core.events``):

  companion_move    {x, y, label?, action?}      fly to a screen point before acting
  companion         {state, label?, level?}      idle|listening|thinking|working|paused|error|done
  ink               {op, x, y, w?, h?, x2?, y2?, r?, label?, ttl?}
                    op = point | circle | arrow | highlight | clear
  confirm_countdown {id, prompt, seconds}        the Cancel / Now pill
  confirm_result    {id}                         hides the pill
  state, level, kill_switch, takeover, act_mode  mapped onto the above

Coordinates arrive in global logical pixels (the compositor layout, same space
as window positions and input). Each monitor's overlay surface is drawn in its
own local logical pixels; :func:`to_local` maps between them.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

STATES = ("idle", "listening", "thinking", "working", "paused", "error", "done")

# Runtime ``state`` events -> companion states.
RUNTIME_STATES = {
    "idle": "idle", "listening": "listening", "thinking": "thinking", "acting": "working",
    "speaking": "done", "error": "error", "dictating": "listening",
}

COLOURS = {
    "idle": (0.66, 0.55, 1.0), "listening": (0.13, 0.83, 0.93), "thinking": (0.93, 0.29, 0.60),
    "working": (0.96, 0.62, 0.04), "paused": (0.58, 0.64, 0.72), "error": (0.96, 0.25, 0.37),
    "done": (0.20, 0.83, 0.60),
}

INK_OPS = ("point", "circle", "arrow", "highlight")
TRAIL_S = 0.18
IDLE_HIDE_S = 2.5


def ease_out_cubic(t: float) -> float:
    t = min(max(t, 0.0), 1.0)
    return 1 - (1 - t) ** 3


@dataclass(frozen=True)
class Monitor:
    """A monitor in the global logical layout (what GDK and Hyprland report)."""

    name: str
    x: int
    y: int
    width: int
    height: int
    scale: float = 1.0

    def contains(self, x: float, y: float) -> bool:
        return self.x <= x < self.x + self.width and self.y <= y < self.y + self.height


def monitor_at(x: float, y: float, monitors: list[Monitor]) -> Monitor | None:
    """The monitor showing (x, y), else the nearest one (points just off an edge)."""
    if not monitors:
        return None
    for m in monitors:
        if m.contains(x, y):
            return m

    def dist(m: Monitor) -> float:
        cx = min(max(x, m.x), m.x + m.width - 1)
        cy = min(max(y, m.y), m.y + m.height - 1)
        return (cx - x) ** 2 + (cy - y) ** 2

    return min(monitors, key=dist)


def to_local(x: float, y: float, monitor: Monitor) -> tuple[float, float]:
    """Global logical px -> this monitor's surface px (also logical; GTK applies the scale)."""
    return x - monitor.x, y - monitor.y


def from_physical(x: float, y: float, monitors: list[Monitor]) -> tuple[float, float]:
    """Screenshot (physical px of one monitor laid out at its logical origin) -> global logical px.

    For callers holding coordinates from a full-resolution capture of a scaled
    monitor: the point's monitor is found by its physical extent.
    """
    for m in monitors:
        if m.x <= x < m.x + m.width * m.scale and m.y <= y < m.y + m.height * m.scale:
            return m.x + (x - m.x) / m.scale, m.y + (y - m.y) / m.scale
    return x, y


@dataclass
class Flight:
    """One eased hop of the companion; duration grows gently with distance."""

    x0: float
    y0: float
    x1: float
    y1: float
    t0: float
    duration: float = 0.0

    def __post_init__(self) -> None:
        if self.duration <= 0:
            dist = math.hypot(self.x1 - self.x0, self.y1 - self.y0)
            self.duration = min(0.42, max(0.12, 0.10 + dist / 4000))

    def position(self, t: float) -> tuple[float, float]:
        k = ease_out_cubic((t - self.t0) / self.duration) if self.duration > 0 else 1.0
        return self.x0 + (self.x1 - self.x0) * k, self.y0 + (self.y1 - self.y0) * k

    def done(self, t: float) -> bool:
        return t - self.t0 >= self.duration - 1e-9


@dataclass
class Ink:
    op: str
    x: float
    y: float
    w: float = 0.0
    h: float = 0.0
    x2: float = 0.0
    y2: float = 0.0
    label: str = ""
    t0: float = 0.0
    ttl: float = 8.0

    def alpha(self, t: float) -> float:
        age = t - self.t0
        if age < 0 or age > self.ttl:
            return 0.0
        fade_in = min(1.0, age / 0.15)
        fade_out = min(1.0, (self.ttl - age) / 0.6)
        return max(0.0, min(fade_in, fade_out))

    def progress(self, t: float) -> float:
        """How much of the stroke is drawn (strokes animate in over 0.35 s)."""
        return ease_out_cubic((t - self.t0) / 0.35)

    def bounds(self) -> tuple[float, float, float, float]:
        if self.op == "arrow":
            return min(self.x, self.x2), min(self.y, self.y2), abs(self.x2 - self.x), abs(self.y2 - self.y)
        if self.op in ("circle", "point") and not self.w:
            r = 28.0 if self.op == "circle" else 10.0
            return self.x - r, self.y - r, 2 * r, 2 * r
        return self.x, self.y, self.w, self.h


@dataclass
class Countdown:
    id: str
    prompt: str
    seconds: float
    t0: float

    def remaining(self, t: float) -> float:
        return max(0.0, self.seconds - (t - self.t0))

    def fraction_left(self, t: float) -> float:
        return self.remaining(t) / self.seconds if self.seconds > 0 else 0.0

    def expired(self, t: float) -> bool:
        return self.remaining(t) <= 0


@dataclass
class PillLayout:
    """Where the countdown pill and its buttons sit on a monitor (local px)."""

    x: float
    y: float
    w: float
    h: float
    cancel: tuple[float, float, float, float]
    now: tuple[float, float, float, float]

    @property
    def rect(self) -> tuple[int, int, int, int]:
        return int(self.x), int(self.y), int(math.ceil(self.w)), int(math.ceil(self.h))

    def hit(self, x: float, y: float) -> str | None:
        for name, (bx, by, bw, bh) in (("cancel", self.cancel), ("now", self.now)):
            if bx <= x <= bx + bw and by <= y <= by + bh:
                return name
        return None


def layout_pill(monitor: Monitor, anchor: tuple[float, float] | None, *, width: float = 360, height: float = 44,
                margin: float = 16) -> PillLayout:
    """Pill under the target when there's room (above it otherwise), else top centre; kept on screen."""
    if anchor is None:
        x, y = (monitor.width - width) / 2, 48.0
    else:
        ax, ay = to_local(*anchor, monitor)
        x = ax - width / 2
        # Below the cursor label when there is room, else above the target.
        y = ay + 58 if ay + 58 + height + margin <= monitor.height else ay - 36 - height
    x = min(max(x, margin), max(margin, monitor.width - width - margin))
    y = min(max(y, margin), max(margin, monitor.height - height - margin))
    bw, bh = 64.0, height - 14
    now = (x + width - bw - 7, y + 7, bw, bh)
    cancel = (now[0] - bw - 6, y + 7, bw, bh)
    return PillLayout(x, y, width, height, cancel, now)


@dataclass
class CompanionModel:
    """Everything the overlay needs to draw the companion, driven by events."""

    monitors: list[Monitor] = field(default_factory=list)
    state: str = "idle"
    label: str = ""
    mode: str = ""
    level: float = 0.0
    pos: tuple[float, float] | None = None
    flight: Flight | None = None
    trail: list[tuple[float, float, float]] = field(default_factory=list)
    ink: list[Ink] = field(default_factory=list)
    countdown: Countdown | None = None
    last_activity: float = -math.inf

    # -- events --------------------------------------------------------------
    def apply(self, ev: dict[str, Any], t: float) -> bool:
        """Update from one event; returns True when something visible changed."""
        kind = ev.get("kind")
        if kind == "companion_move":
            try:
                x, y = float(ev["x"]), float(ev["y"])
            except (KeyError, TypeError, ValueError):
                return False
            self.fly_to(x, y, t)
            if ev.get("label") or ev.get("action"):
                self.label = str(ev.get("label") or ev.get("action") or "")[:60]
            if self.state in ("idle", "done", "thinking"):
                self.state = "working"
            return True
        if kind == "companion":
            st = str(ev.get("state", ""))
            if st in STATES:
                self.state = st
            if "label" in ev:
                self.label = str(ev.get("label") or "")[:60]
            if "level" in ev:
                self.set_level(ev.get("level"))
            self.last_activity = t
            return True
        if kind == "state":
            st = RUNTIME_STATES.get(str(ev.get("state", "")))
            if st is None or (self.state == "paused" and st == "idle"):
                return False
            self.state = st
            if st == "listening":
                self.label = ""
            self.last_activity = t
            return True
        if kind == "level":
            self.set_level(ev.get("level"))
            return self.state == "listening"
        if kind == "ink":
            return self.apply_ink(ev, t)
        if kind == "confirm_countdown":
            try:
                secs = float(ev.get("seconds", 3))
            except (TypeError, ValueError):
                secs = 3.0
            self.countdown = Countdown(str(ev.get("id", "")), str(ev.get("prompt", ""))[:120], max(0.5, secs), t)
            self.last_activity = t
            return True
        if kind == "confirm_result":
            if self.countdown is not None and (not ev.get("id") or str(ev.get("id")) == self.countdown.id):
                self.countdown = None
                return True
            return False
        if kind in ("kill_switch", "takeover"):
            self.state = "paused"
            self.label = "Stopped" if kind == "kill_switch" else "Paused: you took over"
            self.countdown = None
            self.flight = None
            self.last_activity = t
            return True
        if kind == "act_mode":
            self.mode = str(ev.get("mode", ""))
            return True
        return False

    def set_level(self, value: Any) -> None:
        try:
            self.level = min(1.0, max(0.0, float(value)))
        except (TypeError, ValueError):
            pass

    def fly_to(self, x: float, y: float, t: float) -> None:
        start = self.position(t) if self.pos is not None else None
        if start is None:
            m = monitor_at(x, y, self.monitors)
            # First appearance: come in from a little up-left of the target.
            start = (x - 60, y - 60) if m is None else (max(m.x, x - 60), max(m.y, y - 60))
        self.flight = Flight(start[0], start[1], x, y, t)
        self.pos = (x, y)
        self.last_activity = t

    def apply_ink(self, ev: dict[str, Any], t: float) -> bool:
        op = str(ev.get("op", ""))
        if op == "clear":
            changed = bool(self.ink)
            self.ink.clear()
            return changed
        if op not in INK_OPS:
            return False
        try:
            num = {k: float(ev.get(k, 0) or 0) for k in ("x", "y", "w", "h", "x2", "y2", "r")}
            ttl = float(ev.get("ttl", 8.0) or 8.0)
        except (TypeError, ValueError):
            return False
        if op == "circle" and num["r"] and not num["w"]:
            num["w"] = num["h"] = 2 * num["r"]
            num["x"] -= num["r"]
            num["y"] -= num["r"]
        self.ink.append(Ink(op, num["x"], num["y"], num["w"], num["h"], num["x2"], num["y2"],
                            str(ev.get("label", ""))[:80], t, max(0.5, min(ttl, 120.0))))
        self.ink = self.ink[-24:]
        if op in ("point", "arrow"):
            tx, ty = (num["x2"], num["y2"]) if op == "arrow" else (num["x"], num["y"])
            self.fly_to(tx, ty, t)
            if ev.get("label"):
                self.label = str(ev["label"])[:60]
        self.last_activity = t
        return True

    # -- per-frame queries ---------------------------------------------------
    def position(self, t: float) -> tuple[float, float] | None:
        if self.flight is not None:
            return self.flight.position(t)
        return self.pos

    def tick(self, t: float) -> None:
        """Advance animation state: trail samples, expired ink and countdowns."""
        p = self.position(t)
        if p is not None and self.flight is not None:
            if not self.trail or (self.trail[-1][0], self.trail[-1][1]) != p:
                self.trail.append((p[0], p[1], t))
            if self.flight.done(t):
                self.flight = None
        self.trail = [s for s in self.trail if t - s[2] <= TRAIL_S]
        self.ink = [i for i in self.ink if i.alpha(t) > 0 or t < i.t0]
        if self.countdown is not None and self.countdown.expired(t) and t - self.countdown.t0 > self.countdown.seconds + 0.6:
            self.countdown = None

    def trail_points(self, t: float) -> list[tuple[float, float, float]]:
        """(x, y, alpha) for the fading trail, oldest first."""
        return [(x, y, max(0.0, 1 - (t - ts) / TRAIL_S) * 0.6) for x, y, ts in self.trail]

    def cursor_visible(self, t: float) -> bool:
        if self.pos is None:
            return False
        if self.state not in ("idle", "done"):
            return True
        return t - self.last_activity < IDLE_HIDE_S or bool(self.ink) or self.countdown is not None

    def animating(self, t: float) -> bool:
        """Should the overlay redraw at full frame rate?"""
        return (self.flight is not None and not self.flight.done(t)) or bool(self.trail) or bool(self.ink) \
            or self.countdown is not None or self.state in ("listening", "thinking", "working")

    def pill_monitor(self) -> Monitor | None:
        if not self.monitors:
            return None
        if self.pos is not None:
            return monitor_at(*self.pos, self.monitors)
        return self.monitors[0]

    def pill_layout(self, monitor: Monitor) -> PillLayout | None:
        if self.countdown is None or monitor != self.pill_monitor():
            return None
        return layout_pill(monitor, self.pos)

    def input_rects(self, monitor: Monitor) -> list[tuple[int, int, int, int]]:
        """Clickable rectangles on this monitor: only the pill. Everything else is click-through."""
        pill = self.pill_layout(monitor)
        return [pill.rect] if pill is not None else []

    def colour(self) -> tuple[float, float, float]:
        return COLOURS.get(self.state, COLOURS["idle"])
