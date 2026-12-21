"""Fakes for the capture tests: a scripted screen and a backend that shows it."""

from __future__ import annotations

import numpy as np
from PIL import Image, ImageDraw

from incanta.perception.capture.backends import Backend, crop_grab
from incanta.perception.capture.frame import Grab, Thumb, image_thumb
from incanta.perception.screen import Rect, ScreenMap

W, H = 1920, 1080


def desktop(color: int = 235) -> Image.Image:
    """A plain light desktop with a dark title bar, like a real window."""
    img = Image.new("RGB", (W, H), (color, color, color))
    ImageDraw.Draw(img).rectangle((0, 0, W, 30), fill=(40, 40, 40))
    return img


def type_char(img: Image.Image, x: int, y: int) -> Image.Image:
    """One 8x14 'glyph' with 2 px strokes, about what typing a letter changes."""
    out = img.copy()
    d = ImageDraw.Draw(out)
    d.rectangle((x, y, x + 1, y + 13), fill=(20, 20, 20))
    d.rectangle((x, y, x + 7, y + 1), fill=(20, 20, 20))
    d.rectangle((x + 6, y, x + 7, y + 13), fill=(20, 20, 20))
    return out


class ScreenBackend(Backend):
    """Serves whatever ``self.screen`` is; ``t`` comes from a settable clock."""

    name = "fake"

    def __init__(self, screen: Image.Image | None = None, streaming: bool = False, thumb_width: int = 320) -> None:
        super().__init__(thumb_width)
        self.screen = screen or desktop()
        self.streaming = streaming
        self.now = 0.0
        self.seq = 0
        self.dirty = True          # streaming: only redrawn screens produce a thumbnail
        self.grabs = 0
        self.started = self.stopped = False
        self.layout = Rect(0, 0, W, H)

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def show(self, img: Image.Image) -> None:
        self.screen, self.dirty = img, True

    def thumb(self) -> Thumb | None:
        if self.streaming and not self.dirty:
            return None
        self.dirty = False
        self.seq += 1
        return Thumb(image_thumb(self.screen, self.thumb_width), self.now, self.seq)

    def grab(self, region: Rect | None = None, fresh: bool = False) -> Grab:
        self.grabs += 1
        g = Grab(self.screen.copy(), ScreenMap(0, 0, 1.0, 1.0), self.now, self.seq, self.name)
        return crop_grab(g, region) if region is not None else g


def noise_patch(img: Image.Image, box: tuple[int, int, int, int], seed: int) -> Image.Image:
    """Fill ``box`` with random pixels: a playing video."""
    out = img.copy()
    x0, y0, x1, y1 = box
    rng = np.random.default_rng(seed)
    out.paste(Image.fromarray(rng.integers(0, 255, (y1 - y0, x1 - x0, 3), dtype=np.uint8)), (x0, y0))
    return out
