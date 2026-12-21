"""Frames for a vision model: window-cropped, ≤1280 px, JPEG q70.

Sending the focused window instead of the whole display costs fewer image
tokens and keeps the rest of the desktop private. The returned ``Frame``
carries ``scale`` and ``origin``, so a point the model names in JPEG pixels
maps straight back to the logical coordinates the input layer clicks
(``frame.to_screen(px, py)``, same rule as ``perception.screen.ScreenMap``).

Pixels come from the running frame ring when it can supply them (from memory
for the stream, one uncompressed ``grim -g`` for polling), else from
``perception.screen``'s regular capture path.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from typing import Any

from incanta.perception.capture.frame import DEFAULT_MAX_SIDE, DEFAULT_QUALITY, Frame, Grab
from incanta.perception.capture.service import cfg, get_ring
from incanta.perception.screen import Rect

log = logging.getLogger("incanta.perception.capture")

_SEQ = itertools.count(1)


def _clip(rect: Rect, bounds: Rect | None) -> Rect | None:
    if bounds is None:
        return rect
    x0, y0 = max(rect.x, bounds.x), max(rect.y, bounds.y)
    x1 = min(rect.x + rect.width, bounds.x + bounds.width)
    y1 = min(rect.y + rect.height, bounds.y + bounds.height)
    if x1 - x0 < 2 or y1 - y0 < 2:
        return None
    return Rect(x0, y0, x1 - x0, y1 - y0)


def active_window_rect() -> Rect | None:
    """Focused window geometry, logical px, from the desktop adapter."""
    try:
        from incanta.desktop import get_desktop

        win = get_desktop().active_window()
    except Exception:  # noqa: BLE001
        log.debug("no desktop adapter for the window crop", exc_info=True)
        return None
    if win is None or int(win.width) <= 0 or int(win.height) <= 0:
        return None
    return Rect(int(win.x), int(win.y), int(win.width), int(win.height))


def resolve_crop(crop: Any) -> Rect | None:
    """``"window"`` | ``"monitor"`` | ``"screen"`` | ``(x, y, w, h)`` | Rect -> logical rect (None = everything)."""
    from incanta.perception import screen

    layout = screen._layout_rect()
    if crop in (None, "screen", "full"):
        return None
    if isinstance(crop, Rect):
        return _clip(crop, layout)
    if isinstance(crop, (tuple, list)) and len(crop) == 4:
        return _clip(Rect(*(int(v) for v in crop)), layout)
    if crop == "monitor":
        try:
            return screen._monitor_rect("focused")
        except Exception:  # noqa: BLE001
            return None
    if crop == "window":
        win = active_window_rect()
        return _clip(win, layout) if win is not None else None
    raise ValueError(f"unknown crop {crop!r}")


def _fallback(region: Rect | None) -> Grab:
    from incanta.perception import screen

    t = time.monotonic()
    img, smap = screen.capture_mapped(region=region, use_ring=False) if region is not None \
        else screen.capture_mapped(use_ring=False)
    return Grab(img, smap, t, 0, str(img.info.get("incanta_backend", "")))


def model_frame_sync(ctx: Any = None, crop: Any = "window", *, max_side: int | None = None,
                     quality: int | None = None, loop: asyncio.AbstractEventLoop | None = None) -> Frame:
    region = resolve_crop(crop)
    ring = get_ring(ctx, loop=loop)
    grab = ring.snapshot(region) if ring is not None else None
    if grab is None:
        grab = _fallback(region)
    side = int(max_side or cfg("capture.max_side", DEFAULT_MAX_SIDE))
    q = int(quality or cfg("capture.jpeg_quality", DEFAULT_QUALITY))
    return Frame.from_grab(grab, seq=next(_SEQ), kind="model", max_side=side, quality=q, encode=True)


async def model_frame(ctx: Any = None, crop: Any = "window", *, max_side: int | None = None,
                      quality: int | None = None) -> Frame:
    """A model-ready frame of the focused window (or ``crop``), off the event loop.

    Private mode and the black-outs (password fields, hidden apps) are applied
    before the frame is returned; ``safety.privacy.PrivacyBlocked`` is raised
    when the frame may not be sent at all.
    """
    from incanta.safety.privacy import guard_frame

    loop = asyncio.get_running_loop()
    frame = await asyncio.to_thread(model_frame_sync, ctx, crop, max_side=max_side, quality=quality, loop=loop)
    return await asyncio.to_thread(guard_frame, ctx, frame)
