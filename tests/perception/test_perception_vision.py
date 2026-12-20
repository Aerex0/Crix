from __future__ import annotations

import pytest
from PIL import Image

from incanta.perception import vision
from incanta.perception.screen import ScreenMap
from incanta.perception.vision import parse_coords_reply, parse_mark_reply


@pytest.mark.parametrize("reply,expected", [
    ("7", 7), ("Mark 12.", 12), ('{"mark": 3}', 3), ("```json\n{\"number\": 5}\n```", 5),
    ("none", None), ("The answer is box #4", 4), ("99", None),
])
def test_parse_mark_reply(reply, expected):
    assert parse_mark_reply(reply, valid=set(range(1, 20))) == expected


def test_parse_coords_variants():
    W, H = 1000, 500
    assert parse_coords_reply('{"point": [500, 500]}', W, H) == (500, 250, None)
    assert parse_coords_reply('{"x": 0.25, "y": 0.5}', W, H) == (250, 250, None)
    x, y, b = parse_coords_reply('{"bbox": [100, 100, 300, 300]}', W, H)
    assert (x, y) == (200, 100) and b == (100, 50, 200, 100)
    # Gemini: box_2d is [ymin, xmin, ymax, xmax] on 0-1000
    x, y, b = parse_coords_reply('{"box_2d": [0, 0, 1000, 500]}', W, H)
    assert (x, y) == (250, 250)
    # Qwen-style box tokens
    x, y, b = parse_coords_reply("<box>(100,200),(300,400)</box>", W, H)
    assert (x, y) == (200, 150)
    # explicit pixel mode / values > 1000 are pixels
    assert parse_coords_reply("(1200, 300)", 2000, 1000) == (1200, 300, None)
    assert parse_coords_reply("(120, 30)", W, H, mode="pixels") == (120, 30, None)
    assert parse_coords_reply("no idea", W, H) is None


async def test_locate_prefers_atspi(fake_atspi, no_ocr, monkeypatch):
    async def boom(*a, **k):
        raise AssertionError("vision should not be called")
    monkeypatch.setattr(vision, "_ask_vision", boom)
    t = await vision.locate("the Save button")
    assert t.source == "atspi" and (t.x, t.y) == (840, 75) and t.element.id == "4242/0.0.1"


def _fake_capture(monkeypatch):
    img = Image.new("RGB", (800, 600), "white")
    img.info["incanta_map"] = ScreenMap(100, 50, 1.0, 1.0)
    monkeypatch.setattr(vision, "capture_scope", lambda scope=None: (img, None))
    return img


async def test_locate_falls_back_to_marks(fake_atspi, no_ocr, monkeypatch):
    _fake_capture(monkeypatch)
    asked = []

    async def fake_ask(prompt, img, system=None, max_tokens=300):
        asked.append(prompt)
        # Pick the mark labelled "Spell check".
        n = next(line.split(":")[0] for line in prompt.splitlines() if "Spell check" in line)
        return n, 1.0

    monkeypatch.setattr(vision, "_ask_vision", fake_ask)
    from incanta.core.context import ToolContext
    ctx = ToolContext()
    t = await vision.locate("the green tick thing at the bottom", ctx)
    assert t.source == "marks" and t.label == "Spell check"
    assert "marks" in ctx.state and asked


async def test_locate_coords_last_resort(fake_atspi, no_ocr, monkeypatch):
    fake_atspi.snapshot = {"ok": False, "error": "application not on the accessibility bus"}
    _fake_capture(monkeypatch)
    replies = iter(["none", '{"point": [500, 500]}'])

    async def fake_ask(prompt, img, system=None, max_tokens=300):
        return next(replies), 1.0

    monkeypatch.setattr(vision, "_ask_vision", fake_ask)
    monkeypatch.setattr("incanta.perception.marks.detect_boxes", lambda *a, **k: [(10, 10, 50, 20), (100, 100, 50, 20), (300, 300, 80, 30)])
    t = await vision.locate("the settings gear")
    assert t.source == "coords" and (t.x, t.y) == (500, 350)  # 400,300 in image + window origin


async def test_locate_not_found_reports_reasons(fake_atspi, no_ocr, monkeypatch):
    fake_atspi.snapshot = {"ok": False, "error": "application not on the accessibility bus"}
    _fake_capture(monkeypatch)
    t = None
    with pytest.raises(vision.NotFound) as ei:
        t = await vision.locate("anything", allow_vision=False)
    assert "ocr: unavailable" in str(ei.value) and t is None
