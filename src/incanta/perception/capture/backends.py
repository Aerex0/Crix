"""Pixel sources for the frame ring.

Every backend answers two questions:

* ``thumb()``: a small grey thumbnail of what is on screen now, or ``None``
  when nothing was redrawn since the last call (a stream only delivers frames
  on damage). Called every tick, so it must be cheap.
* ``grab(region)``: full-resolution pixels with their logical mapping. Called
  only when the gate reports a change, or when someone needs a model frame.

Polling backends here (``grim`` on wlroots, the X11 root window) capture the
full screen once per tick as uncompressed PPM and derive the thumbnail from it,
so a change frame costs no second capture. ``grim -t ppm`` is about 3x faster
than the PNG path ``perception.screen`` used per step, because PNG compression
was most of the cost. The streaming backend lives in ``portal.py``.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time
from typing import Callable

from incanta.perception.capture.frame import Grab, Thumb, grey_thumb, image_thumb, ppm_array, ppm_image
from incanta.perception.screen import Rect, ScreenMap

log = logging.getLogger("incanta.perception.capture")

Runner = Callable[[list[str], float], bytes]


class BackendError(RuntimeError):
    pass


def _run(cmd: list[str], timeout: float) -> bytes:
    proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
    if proc.returncode != 0 or not proc.stdout:
        raise BackendError(f"{cmd[0]} failed: {proc.stderr.decode(errors='replace').strip()[:200]}")
    return proc.stdout


class Backend:
    """Interface and shared bits. Subclasses override what they support."""

    name = "none"
    streaming = False          # True: frames are pushed, ticks are nearly free
    default_fps = 2.0

    def __init__(self, thumb_width: int = 320) -> None:
        self.thumb_width = thumb_width
        self.layout: Rect | None = None

    def start(self) -> None:
        """Prepare (may block briefly). Raise ``BackendError`` if unusable."""

    def stop(self) -> None:
        """Release processes and sessions."""

    def thumb(self) -> Thumb | None:
        raise NotImplementedError

    def grab(self, region: Rect | None = None, fresh: bool = False) -> Grab:
        raise NotImplementedError

    def covers(self, region: Rect) -> bool:
        """Whether ``grab`` can return ``region`` from this backend's pixels."""
        lay = self.layout
        if lay is None:
            return True
        return (region.x >= lay.x and region.y >= lay.y and region.x + region.width <= lay.x + lay.width
                and region.y + region.height <= lay.y + lay.height)

    def child_pids(self) -> list[int]:
        """Helper processes whose CPU time belongs to this backend."""
        return []

    def thumb_map(self, thumb_w: int, thumb_h: int) -> ScreenMap:
        """Mapping from thumbnail pixels to logical coordinates (for change boxes)."""
        lay = self.layout
        if lay is None or not lay.width:
            return ScreenMap()
        return ScreenMap(lay.x, lay.y, thumb_w / lay.width, thumb_h / lay.height)


def crop_grab(grab: Grab, region: Rect) -> Grab:
    """Cut ``region`` (logical) out of a larger grab, keeping the mapping exact."""
    sm = grab.smap
    x0, y0 = sm.to_image(region.x, region.y)
    x1, y1 = sm.to_image(region.x + region.width, region.y + region.height)
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(grab.image.width, x1), min(grab.image.height, y1)
    if x1 <= x0 or y1 <= y0:
        raise BackendError("region is outside the captured area")
    img = grab.image.crop((x0, y0, x1, y1))
    ox, oy = sm.to_logical(x0, y0)
    return Grab(img, ScreenMap(ox, oy, sm.scale_x, sm.scale_y), grab.t, grab.seq, grab.backend)


# ---------------------------------------------------------------------------
# grim (wlroots: Hyprland, Sway, river, labwc, ...)
# ---------------------------------------------------------------------------


class GrimBackend(Backend):
    name = "grim"
    default_fps = 2.0

    def __init__(self, thumb_width: int = 320, logical: bool = True, run: Runner | None = None,
                 layout: Callable[[], Rect | None] | None = None) -> None:
        super().__init__(thumb_width)
        self.logical = logical
        self._run = run or _run
        self._layout_fn = layout
        self._last: tuple[bytes, float, int] | None = None
        self._seq = 0

    def start(self) -> None:
        if self._run is _run and not shutil.which("grim"):
            raise BackendError("grim is not installed")
        self.layout = self._layout()

    def _layout(self) -> Rect | None:
        if self._layout_fn is not None:
            return self._layout_fn()
        from incanta.perception import screen

        return screen._layout_rect()

    def _cmd(self, region: Rect | None = None) -> list[str]:
        cmd = ["grim", "-t", "ppm"]
        if self.logical:
            cmd += ["-s", "1"]
        if region is not None:
            cmd += ["-g", region.geometry()]
        return cmd + ["-"]

    def _map(self, width: int, height: int, ref: Rect | None) -> ScreenMap:
        if ref is None or not ref.width or not ref.height:
            return ScreenMap()
        return ScreenMap(ref.x, ref.y, width / ref.width, height / ref.height)

    def thumb(self) -> Thumb:
        t = time.monotonic()
        data = self._run(self._cmd(), 5.0)
        self._seq += 1
        self._last = (data, t, self._seq)
        return Thumb(grey_thumb(ppm_array(data), self.thumb_width), t, self._seq)

    def grab(self, region: Rect | None = None, fresh: bool = False) -> Grab:
        if region is not None:
            t = time.monotonic()
            img = ppm_image(self._run(self._cmd(region), 5.0))
            return Grab(img, self._map(img.width, img.height, region), t, self._seq, self.name)
        if fresh or self._last is None:
            self.thumb()
        assert self._last is not None
        data, t, seq = self._last
        img = ppm_image(data)
        return Grab(img, self._map(img.width, img.height, self.layout), t, seq, self.name)

    def covers(self, region: Rect) -> bool:
        return True  # grim -g captures any logical region directly


# ---------------------------------------------------------------------------
# X11 root window
# ---------------------------------------------------------------------------


class X11Backend(Backend):
    name = "x11"
    default_fps = 2.0

    def __init__(self, thumb_width: int = 320, grab_fn: Callable[[], object] | None = None) -> None:
        super().__init__(thumb_width)
        self._grab_fn = grab_fn
        self._last: tuple[object, float, int] | None = None
        self._seq = 0

    def start(self) -> None:
        if self._grab_fn is None:
            if not os.environ.get("DISPLAY"):
                raise BackendError("no X11 display")
            try:
                from PIL import ImageGrab  # noqa: F401
            except Exception as e:  # noqa: BLE001
                raise BackendError(f"PIL.ImageGrab unavailable: {e}") from e
        img = self._capture()
        self.layout = Rect(0, 0, img.width, img.height)  # type: ignore[attr-defined]

    def _capture(self):  # type: ignore[no-untyped-def]
        if self._grab_fn is not None:
            return self._grab_fn()
        from PIL import ImageGrab

        return ImageGrab.grab(all_screens=True).convert("RGB")

    def thumb(self) -> Thumb:
        t = time.monotonic()
        img = self._capture()
        self._seq += 1
        self._last = (img, t, self._seq)
        return Thumb(image_thumb(img, self.thumb_width), t, self._seq)  # type: ignore[arg-type]

    def grab(self, region: Rect | None = None, fresh: bool = False) -> Grab:
        if fresh or self._last is None:
            self.thumb()
        assert self._last is not None
        img, t, seq = self._last
        full = Grab(img, ScreenMap(), t, seq, self.name)  # type: ignore[arg-type]
        return crop_grab(full, region) if region is not None else full


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


def session_kind() -> str:
    """wlroots | gnome | kde | x11 | wayland (unknown compositor)."""
    from incanta.perception import screen

    kind = screen._session()
    if kind == "wlroots" and not (os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") or os.environ.get("SWAYSOCK")):
        return "wayland"
    return kind


def candidates(forced: str = "auto", portal_ready: bool = False) -> list[str]:
    """Backends to try, best first.

    The portal stream wins whenever it is ready (granted once, helper present):
    it is the only one that costs nothing per tick. Without it, wlroots uses
    grim, X11 the root window, and GNOME/KDE Wayland have no silent fallback
    (their compositors do not expose screencopy), so they need the portal.
    """
    if forced and forced != "auto":
        return [forced]
    kind = session_kind()
    order: list[str] = ["portal"] if portal_ready else []
    if kind == "x11":
        order += ["x11", "grim"]
    elif kind in ("wlroots", "wayland"):
        order += ["grim"]
    return order
