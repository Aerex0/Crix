"""Frames, thumbnails and raw pixel helpers for the frame ring.

A ``Frame`` is what the rest of Incanta sees: a JPEG plus the numbers that map
its pixels back to logical screen coordinates (``logical = origin + px / scale``,
the same rule as ``perception.screen.ScreenMap``). The JPEG is encoded lazily:
most ring frames are only used for their timestamp ("did the screen react
after my click?"), so paying for an encode on every change would be waste.
"""

from __future__ import annotations

import io
import threading
from dataclasses import dataclass
from typing import Any

import numpy as np
from PIL import Image

from incanta.perception.screen import ScreenMap

DEFAULT_MAX_SIDE = 1280
DEFAULT_QUALITY = 70


@dataclass
class Thumb:
    """A small grey picture of the screen, used only by the change gate.

    ``t`` is the monotonic capture time of the pixels it was made from, and
    ``seq`` the backend's own frame counter (so the ring can tell whether a
    later full grab shows the same pixels).
    """

    grey: np.ndarray  # (h, w) uint8
    t: float
    seq: int = 0


@dataclass
class Grab:
    """A full-resolution capture: pixels plus their logical mapping."""

    image: Image.Image
    smap: ScreenMap
    t: float
    seq: int = 0
    backend: str = ""


def fit_size(width: int, height: int, max_side: int) -> tuple[int, int, float]:
    """Size that fits ``max_side`` on the long edge, and the factor applied."""
    longest = max(width, height)
    if not max_side or longest <= max_side:
        return width, height, 1.0
    f = max_side / longest
    return max(1, round(width * f)), max(1, round(height * f)), f


def encode_jpeg(img: Image.Image, quality: int = DEFAULT_QUALITY) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=int(quality))
    return buf.getvalue()


class Frame:
    """One picture of (part of) the screen.

    Public fields follow the capture contract: ``jpeg``, ``width``, ``height``
    (of the JPEG), ``t`` (monotonic capture time), ``seq``, ``scale`` (JPEG
    pixels per logical pixel) and ``origin`` (logical top-left). Extra fields
    say why the ring kept it (``kind``: first | change | heartbeat | model |
    snapshot) and where the change was (``box``, logical ``x, y, w, h``).
    """

    __slots__ = ("width", "height", "t", "seq", "scale", "origin", "kind", "box", "backend",
                 "received", "quality", "_jpeg", "_source", "_lock")

    def __init__(self, *, width: int, height: int, t: float, seq: int, scale: float,
                 origin: tuple[int, int], jpeg: bytes | None = None, source: Image.Image | None = None,
                 kind: str = "change", box: tuple[int, int, int, int] | None = None,
                 backend: str = "", received: float | None = None, quality: int = DEFAULT_QUALITY) -> None:
        if jpeg is None and source is None:
            raise ValueError("a frame needs pixels: jpeg or source")
        self.width, self.height = int(width), int(height)
        self.t, self.seq = float(t), int(seq)
        self.scale, self.origin = float(scale), (int(origin[0]), int(origin[1]))
        self.kind, self.box, self.backend = kind, box, backend
        self.received = float(t if received is None else received)
        self.quality = int(quality)
        self._jpeg = jpeg
        self._source = source  # already resized to width x height when set
        self._lock = threading.Lock()

    # -- construction -------------------------------------------------------

    @classmethod
    def from_grab(cls, grab: Grab, *, seq: int, kind: str, max_side: int = DEFAULT_MAX_SIDE,
                  quality: int = DEFAULT_QUALITY, box: tuple[int, int, int, int] | None = None,
                  received: float | None = None, encode: bool = False) -> "Frame":
        """Frame for a whole grab, downscaled so the long edge is at most ``max_side``."""
        img = grab.image
        w, h, f = fit_size(img.width, img.height, max_side)
        if f != 1.0:
            img = img.resize((w, h), Image.BILINEAR)
        frame = cls(width=w, height=h, t=grab.t, seq=seq, scale=grab.smap.scale_x * f,
                    origin=(grab.smap.origin_x, grab.smap.origin_y), source=img, kind=kind, box=box,
                    backend=grab.backend, received=received, quality=quality)
        if encode:
            frame.freeze()
        return frame

    def with_meta(self, *, seq: int, t: float, kind: str, received: float | None = None) -> "Frame":
        """Same pixels, new identity: a heartbeat over a screen that did not change."""
        return Frame(width=self.width, height=self.height, t=t, seq=seq, scale=self.scale, origin=self.origin,
                     jpeg=self._jpeg, source=self._source, kind=kind, box=None, backend=self.backend,
                     received=received, quality=self.quality)

    # -- pixels --------------------------------------------------------------

    @property
    def jpeg(self) -> bytes:
        with self._lock:
            if self._jpeg is None:
                assert self._source is not None
                self._jpeg = encode_jpeg(self._source, self.quality)
            return self._jpeg

    def freeze(self) -> None:
        """Encode now and let go of the raw pixels (older ring entries)."""
        _ = self.jpeg
        with self._lock:
            self._source = None

    def image(self) -> Image.Image:
        """The frame as a PIL image (decoded from the JPEG if the raw pixels are gone)."""
        with self._lock:
            src = self._source
        if src is not None:
            return src
        with Image.open(io.BytesIO(self.jpeg)) as im:
            im.load()
            return im.convert("RGB")

    # -- coordinates -----------------------------------------------------------

    def screen_map(self) -> ScreenMap:
        return ScreenMap(self.origin[0], self.origin[1], self.scale, self.scale)

    def to_screen(self, px: float, py: float) -> tuple[int, int]:
        """JPEG pixel -> logical screen coordinate (what ``incanta.input`` clicks)."""
        return self.screen_map().to_logical(px, py)

    def to_image(self, x: float, y: float) -> tuple[int, int]:
        return self.screen_map().to_image(x, y)

    def bounds(self) -> tuple[int, int, int, int]:
        """Logical ``x, y, w, h`` the frame covers."""
        return (self.origin[0], self.origin[1], round(self.width / self.scale), round(self.height / self.scale))

    def data_url(self) -> str:
        import base64

        return "data:image/jpeg;base64," + base64.b64encode(self.jpeg).decode()

    def __repr__(self) -> str:
        return (f"Frame(seq={self.seq}, kind={self.kind}, {self.width}x{self.height}, t={self.t:.3f}, "
                f"scale={self.scale:.3f}, origin={self.origin}, box={self.box})")


# ---------------------------------------------------------------------------
# Raw pixels -> thumbnails
# ---------------------------------------------------------------------------


def parse_ppm(data: bytes) -> tuple[int, int, int]:
    """Return ``(width, height, offset)`` of a binary P6 PPM (what ``grim -t ppm`` writes)."""
    if not data.startswith(b"P6"):
        raise ValueError("not a binary PPM")
    fields: list[bytes] = []
    i = 2
    n = len(data)
    while len(fields) < 3:
        while i < n and data[i:i + 1].isspace():
            i += 1
        if data[i:i + 1] == b"#":
            i = data.index(b"\n", i) + 1
            continue
        j = i
        while j < n and not data[j:j + 1].isspace():
            j += 1
        fields.append(data[i:j])
        i = j
    width, height, maxval = (int(f) for f in fields)
    if maxval != 255:
        raise ValueError("only 8-bit PPM is supported")
    return width, height, i + 1


def ppm_array(data: bytes) -> np.ndarray:
    """Zero-copy ``(h, w, 3)`` view of a PPM's pixels."""
    w, h, off = parse_ppm(data)
    return np.frombuffer(data, np.uint8, w * h * 3, off).reshape(h, w, 3)


def ppm_image(data: bytes) -> Image.Image:
    w, h, off = parse_ppm(data)
    return Image.frombuffer("RGB", (w, h), data[off:off + w * h * 3], "raw", "RGB", 0, 1).copy()


def grey_thumb(rgb: np.ndarray, width: int = 320, channels: str = "RGB") -> np.ndarray:
    """Box-filtered grey thumbnail, about ``width`` wide.

    Rows and columns are first sampled every other pixel (halves the work and
    still sees one-pixel strokes most of the time), then averaged in blocks.
    Averaging rather than point sampling is what lets a single typed character
    move a cell's mean enough to be seen.
    """
    h, w = rgb.shape[:2]
    step = 2 if w >= width * 4 else 1
    sub = rgb[::step, ::step]
    r, g, b = (channels.index(c) for c in "RGB")
    grey = (sub[..., r].astype(np.uint16) * 77 + sub[..., g].astype(np.uint16) * 150
            + sub[..., b].astype(np.uint16) * 29) >> 8
    block = max(1, sub.shape[1] // width)
    hh, ww = (grey.shape[0] // block) * block, (grey.shape[1] // block) * block
    if block > 1:
        grey = grey[:hh, :ww].reshape(hh // block, block, ww // block, block).mean(axis=(1, 3))
    return np.asarray(grey, dtype=np.uint8) if grey.dtype != np.uint8 else grey


def image_thumb(img: Image.Image, width: int = 320) -> np.ndarray:
    """Thumbnail from a PIL image (X11 and tests)."""
    return grey_thumb(np.asarray(img.convert("RGB")), width)


def raw_image(data: bytes | memoryview, width: int, height: int, stride: int, fmt: str) -> Image.Image:
    """PIL image from a 32-bit PipeWire buffer (BGRx, RGBx, BGRA, RGBA, xRGB, xBGR)."""
    mode = {"BGRx": "BGRX", "BGRA": "BGRA", "RGBx": "RGBX", "RGBA": "RGBA", "xRGB": "XRGB", "xBGR": "XBGR",
            "ARGB": "ARGB", "ABGR": "ABGR"}.get(fmt)
    if mode is None:
        raise ValueError(f"unsupported pixel format {fmt!r}")
    return Image.frombuffer("RGB", (width, height), bytes(data), "raw", mode, stride, 1)


def describe(frame: Frame | None) -> dict[str, Any]:
    """Small dict for logs and the probe command."""
    if frame is None:
        return {}
    return {"seq": frame.seq, "kind": frame.kind, "size": [frame.width, frame.height], "t": round(frame.t, 3),
            "scale": round(frame.scale, 4), "origin": list(frame.origin), "box": frame.box, "backend": frame.backend}
