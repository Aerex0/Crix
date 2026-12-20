"""Absolute pointer placement: teleport (default) or a short human-like glide.

Teleporting is exact and instant and is right for almost everything. Some UIs
only open a submenu or show a tooltip when the pointer *travels* over them;
for those the glide setting moves in 10-15 eased steps over ~200 ms along a
slightly curved path, like a hand would.

Warp backends, best first (``input.pointer.backend``):
  desktop  the compositor's own warp: Hyprland ``movecursor`` / ``hl.dsp.cursor.move``,
           sway ``seat cursor set`` (exact under scaling, ~0.3 ms per step)
  portal   RemoteDesktop ``NotifyPointerMotionAbsolute`` (GNOME/KDE, opt-in: asks once)
  backend  whatever the input backend does (xdotool on X11, ydotool absolute last)

Config (``[input.pointer]``): motion = "teleport" | "glide", glide_steps, glide_ms, backend.
"""

from __future__ import annotations

import math
import random
import time
from collections.abc import Callable
from dataclasses import dataclass

Warp = Callable[[int, int], None]


def ease_in_out_cubic(t: float) -> float:
    t = min(max(t, 0.0), 1.0)
    return 4 * t * t * t if t < 0.5 else 1 - (-2 * t + 2) ** 3 / 2


def ease_out_cubic(t: float) -> float:
    t = min(max(t, 0.0), 1.0)
    return 1 - (1 - t) ** 3


@dataclass(frozen=True)
class GlideSettings:
    steps: int = 12
    duration_ms: int = 200
    # Sideways bow of the path, as a fraction of the distance (0 = straight line).
    curve: float = 0.08

    def clamp(self) -> "GlideSettings":
        return GlideSettings(min(max(int(self.steps), 2), 60), min(max(int(self.duration_ms), 0), 2000),
                             min(max(float(self.curve), 0.0), 0.5))


def glide_path(x0: float, y0: float, x1: float, y1: float, settings: GlideSettings = GlideSettings(),
               rng: random.Random | None = None) -> list[tuple[int, int]]:
    """Points from (x0, y0) (exclusive) to (x1, y1) (inclusive), eased along a quadratic bow.

    Short hops (< 8 px) are a single step. The last point is always the exact
    target, so a glide never lands off by a pixel.
    """
    s = settings.clamp()
    dist = math.hypot(x1 - x0, y1 - y0)
    if dist < 8:
        return [(int(round(x1)), int(round(y1)))]
    steps = max(2, min(s.steps, int(dist // 6) + 2))
    rng = rng or random.Random(int(x0 * 31 + y0 * 17 + x1 * 7 + y1))
    # Control point: midpoint pushed sideways by a bow that depends on the distance.
    bow = s.curve * dist * rng.choice((-1, 1)) * (0.6 + 0.4 * rng.random())
    nx, ny = -(y1 - y0) / dist, (x1 - x0) / dist
    cx, cy = (x0 + x1) / 2 + nx * bow, (y0 + y1) / 2 + ny * bow
    pts: list[tuple[int, int]] = []
    for i in range(1, steps + 1):
        t = ease_in_out_cubic(i / steps)
        bx = (1 - t) ** 2 * x0 + 2 * (1 - t) * t * cx + t * t * x1
        by = (1 - t) ** 2 * y0 + 2 * (1 - t) * t * cy + t * t * y1
        p = (int(round(bx)), int(round(by)))
        if not pts or p != pts[-1]:
            pts.append(p)
    pts[-1] = (int(round(x1)), int(round(y1)))
    return pts


def glide(warp: Warp, start: tuple[int, int] | None, target: tuple[int, int], settings: GlideSettings = GlideSettings(),
          *, sleep: Callable[[float], None] = time.sleep, should_stop: Callable[[], bool] = lambda: False) -> int:
    """Move along :func:`glide_path`; returns steps taken. Stops early if ``should_stop()``."""
    if start is None:
        warp(*target)
        return 1
    pts = glide_path(start[0], start[1], target[0], target[1], settings)
    pause = settings.clamp().duration_ms / 1000 / max(1, len(pts))
    for i, (x, y) in enumerate(pts, 1):
        if should_stop():
            return i - 1
        warp(x, y)
        if i < len(pts):
            sleep(pause)
    return len(pts)


def _cfg(key: str, default):
    try:
        from incanta.config import get_config

        return get_config().get(key, default)
    except Exception:  # noqa: BLE001
        return default


def motion_mode() -> str:
    m = str(_cfg("input.pointer.motion", "teleport")).lower()
    return m if m in ("teleport", "glide") else "teleport"


def glide_settings() -> GlideSettings:
    return GlideSettings(int(_cfg("input.pointer.glide_steps", 12)), int(_cfg("input.pointer.glide_ms", 200)),
                         float(_cfg("input.pointer.glide_curve", 0.08))).clamp()


def desktop_warp() -> tuple[Warp | None, Callable[[], tuple[int, int]] | None]:
    """The compositor's (warp, read position) pair, when it has them."""
    try:
        from incanta.desktop import get_desktop

        d = get_desktop()
    except Exception:  # noqa: BLE001
        return None, None
    warp = getattr(d, "move_cursor", None)
    read = getattr(d, "cursor_position", None)
    return warp, read


def portal_warp() -> Warp | None:
    """RemoteDesktop absolute motion. Starts the portal session (asks the user once)."""
    from incanta.input.portal import get_portal

    client = get_portal()
    if client is None:
        return None
    if not client.streams:
        client.rd_start()
    return lambda x, y: client.rd_motion(x, y)


def choose_warp(backend: str | None = None) -> tuple[str, Warp | None]:
    """(name, warp) for ``input.pointer.backend`` = auto | desktop | portal | backend."""
    pref = (backend or str(_cfg("input.pointer.backend", "auto"))).lower()
    if pref in ("auto", "desktop"):
        warp, _ = desktop_warp()
        if warp is not None:
            return "desktop", warp
    if pref == "portal":
        try:
            warp = portal_warp()
        except Exception:  # noqa: BLE001
            warp = None
        if warp is not None:
            return "portal", warp
    return "backend", None
