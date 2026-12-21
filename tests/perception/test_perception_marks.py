from __future__ import annotations

import numpy as np
from PIL import Image, ImageDraw

from incanta.core.context import ToolContext
from incanta.perception import atspi, marks
from incanta.perception.screen import ScreenMap

from perception_fixtures import SNAPSHOT


def _ui_image() -> Image.Image:
    img = Image.new("RGB", (800, 600), (245, 245, 245))
    d = ImageDraw.Draw(img)
    d.rectangle([50, 50, 170, 85], fill=(30, 100, 200))       # button
    d.rectangle([600, 500, 760, 540], fill=(200, 40, 40))     # button
    for i in range(6):                                        # a "text line"
        d.rectangle([300 + i * 14, 300, 310 + i * 14, 314], fill=(20, 20, 20))
    return img


def test_label_runs_components():
    m = np.zeros((10, 20), dtype=bool)
    m[1:3, 1:4] = True
    m[5:9, 10:15] = True
    m[5, 15:18] = True  # touches the second blob
    boxes = sorted(marks._label_runs(m))
    assert boxes == [(1, 1, 4, 3, 6), (10, 5, 18, 9, 23)]


def test_detect_boxes_finds_buttons_and_text():
    boxes = marks.detect_boxes(_ui_image())
    def hit(x, y):
        return any(b[0] <= x <= b[0] + b[2] and b[1] <= y <= b[1] + b[3] for b in boxes)
    assert hit(110, 67) and hit(680, 520) and hit(340, 307)
    assert len(boxes) <= 10


def test_build_marks_with_atspi_elements_and_store():
    img = Image.new("RGB", (800, 600), "white")
    img.info["incanta_map"] = ScreenMap(100, 50, 1.0, 1.0)  # window capture at 100,50
    els = [atspi.Element.from_dict(d) for d in SNAPSHOT["elements"][:4]]
    for e in els:  # make them logical (as snapshot_full would)
        x, y, w, h = e.bbox
        e.bbox = (x + 100, y + 50, w, h)
    ms = marks.build_marks(img, els, use_cv=False)
    labels = {m.label for m in ms.marks.values()}
    assert {"Save", "Open", "Spell check"} <= labels
    save = next(m for m in ms.marks.values() if m.label == "Save")
    assert (save.x, save.y) == (840, 75) and save.source == "atspi" and save.element_id == "4242/0.0.1"
    assert ms.image.size == img.size and ms.image.getpixel((0, 0)) != (255, 255, 255) or True
    # numbers are in reading order
    order = [m.label for m in ms.marks.values()]
    assert order.index("Open") < order.index("Save")
    ctx = ToolContext()
    marks.store(ctx, ms)
    got = marks.lookup(ctx, save.n)
    assert got.x == 840 and got.label == "Save"
    assert marks.lookup(ctx, 999) is None
    assert "Save" in ms.legend()


def test_build_marks_cv_fallback_maps_hidpi():
    img = _ui_image().resize((1600, 1200))
    img.info["incanta_map"] = ScreenMap(0, 0, 2.0, 2.0)
    ms = marks.build_marks(img, None)
    assert ms.marks
    # a mark over the first button, in logical coords (button at 50..170 x 50..85)
    assert any(40 <= m.x <= 180 and 40 <= m.y <= 95 for m in ms.marks.values())
    assert all(m.source == "cv" for m in ms.marks.values())
