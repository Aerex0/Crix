"""What the model looks at on each screen-mode step.

    obs = await observe(ctx)                 # newest frame + element table
    obs = await observe(ctx, zoom=(x, y, w, h))

The frame comes from the frame ring when it is running (no capture cost, at
most 1280 px, cropped to the focused window); otherwise one screenshot is taken
the old way and shrunk the same way. The element table comes from the
accessibility snapshot when available. Either part may be missing: the loop
then works with what it has (a text-only model can drive with the table alone).
"""

from __future__ import annotations

import asyncio
import io
import logging
import time
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("incanta.observe")

MAX_SIDE = 1280
JPEG_QUALITY = 70
ZOOM_SIDE = 768


@dataclass
class ShotFrame:
    """A frame taken without the ring; same fields as the ring's ``Frame``."""

    jpeg: bytes
    width: int
    height: int
    t: float
    seq: int = 0
    scale: float = 1.0
    origin: tuple[int, int] = (0, 0)


@dataclass
class Observation:
    frame: Any = None          # Frame | ShotFrame | None
    table: Any = None          # ElementTable | None
    zoom: bytes | None = None  # JPEG of the region the model asked to inspect
    taken_ms: float = 0.0

    @property
    def bounds(self) -> tuple[int, int] | None:
        if self.frame is None:
            return None
        return int(self.frame.width), int(self.frame.height)


def grab_frame() -> ShotFrame:
    """One screenshot of the focused window, shrunk to a model frame (blocking)."""
    from incanta.perception import screen

    try:
        img, smap = screen.capture_mapped(window="active")
    except Exception:  # noqa: BLE001 - no window geometry: take the whole layout
        img, smap = screen.capture_mapped()
    small, factor = screen.downscale(img, MAX_SIDE)
    smap = smap.scaled(factor) if factor != 1.0 else smap
    buf = io.BytesIO()
    small.convert("RGB").save(buf, format="JPEG", quality=JPEG_QUALITY)
    return ShotFrame(buf.getvalue(), small.width, small.height, time.monotonic(), 0,
                     float(smap.scale_x), (int(smap.origin_x), int(smap.origin_y)))


async def latest_frame(ctx: Any) -> Any:
    """The newest model frame: the ring if running, else a fresh screenshot.

    Both go through the privacy pass; a frame private mode forbids is None
    (the model then works from the element table alone).
    """
    from incanta.safety.privacy import PrivacyBlocked, guard_frame

    try:
        from incanta.perception.capture import model_frame  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001 - capture module not installed
        model_frame = None
    if model_frame is not None:
        try:
            return await model_frame(ctx, crop="window")
        except PrivacyBlocked as e:
            log.info("no frame: %s", e)
            return None
        except Exception as e:  # noqa: BLE001
            log.info("frame ring unavailable (%s); taking a screenshot", e)
    try:
        frame = await asyncio.to_thread(grab_frame)
        return await asyncio.to_thread(guard_frame, ctx, frame)
    except PrivacyBlocked as e:
        log.info("no frame: %s", e)
        return None
    except Exception as e:  # noqa: BLE001
        log.info("screenshot failed: %s", e)
        return None


async def element_table(ctx: Any) -> Any:
    try:
        from incanta.perception.elements import snapshot  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001 - elements module not installed
        return None
    try:
        return await snapshot(ctx, scope="focused")
    except Exception as e:  # noqa: BLE001
        log.info("element snapshot failed: %s", e)
        return None


def crop_zoom(jpeg: bytes, box: tuple[int, int, int, int]) -> bytes | None:
    """Cut ``box`` (frame pixels) out of a frame and enlarge it for a closer look."""
    try:
        from PIL import Image

        img = Image.open(io.BytesIO(jpeg))
        x, y, w, h = box
        part = img.crop((max(0, x), max(0, y), min(img.width, x + w), min(img.height, y + h)))
        if not part.width or not part.height:
            return None
        f = min(ZOOM_SIDE / max(part.size), 4.0)
        if f > 1:
            part = part.resize((round(part.width * f), round(part.height * f)), Image.LANCZOS)
        buf = io.BytesIO()
        part.convert("RGB").save(buf, format="JPEG", quality=80)
        return buf.getvalue()
    except Exception as e:  # noqa: BLE001
        log.info("zoom crop failed: %s", e)
        return None


async def observe(ctx: Any, zoom: tuple[int, int, int, int] | None = None) -> Observation:
    """Frame and element table, fetched in parallel."""
    started = time.monotonic()
    frame, table = await asyncio.gather(latest_frame(ctx), element_table(ctx))
    obs = Observation(frame, table)
    if zoom is not None and frame is not None:
        obs.zoom = crop_zoom(frame.jpeg, zoom)
    obs.taken_ms = round((time.monotonic() - started) * 1000, 1)
    return obs


async def settle(ctx: Any, since: float, timeout: float = 2.0) -> tuple[bool | None, int, str]:
    """Wait until the screen reacts to the last input: (changed, waited ms, how).

    ``changed`` is None when no settle signal exists; we then pause briefly.
    """
    try:
        from incanta.perception.settle import wait_settle  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001 - settle module not installed
        wait_settle = None
    if wait_settle is not None:
        try:
            res = await wait_settle(ctx, since, timeout)
            return bool(res.changed), int(res.waited_ms), str(res.how)
        except Exception as e:  # noqa: BLE001
            log.info("settle failed: %s", e)
    await asyncio.sleep(0.35)
    return None, 350, "sleep"
