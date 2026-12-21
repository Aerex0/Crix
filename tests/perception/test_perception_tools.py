from __future__ import annotations

from PIL import Image

import incanta.tools.screen as ts
from incanta.core.context import ToolContext
from incanta.core.tools import REGISTRY, Risk
from incanta.perception import vision
from incanta.perception.screen import ScreenMap


def test_tools_registered_with_risks():
    expect = {"look_at_screen": Risk.SAFE, "read_screen_text": Risk.SAFE, "list_ui_elements": Risk.SAFE,
              "click_element": Risk.LOW, "type_into": Risk.LOW, "show_marks": Risk.SAFE, "click_mark": Risk.LOW,
              "take_screenshot": Risk.SAFE, "wait_for_text": Risk.SAFE}
    for name, risk in expect.items():
        assert REGISTRY.get(name).risk == risk, name


def _img(monkeypatch):
    img = Image.new("RGB", (800, 600), "white")
    img.info["incanta_map"] = ScreenMap(100, 50, 1.0, 1.0)
    monkeypatch.setattr(vision, "capture_scope", lambda scope=None: (img, None))
    monkeypatch.setattr(ts.asyncio, "sleep", _nosleep)
    return img


async def _nosleep(*a, **k):
    return None


async def test_list_ui_elements(fake_atspi):
    ctx = ToolContext()
    r = await ts.list_ui_elements(ctx, role="button")
    assert r.ok and "Save" in r.output and "Spell check" not in r.output
    assert "4242/0.0.1" in ctx.state["ui_elements"]


async def test_click_element_by_description(fake_atspi, fake_input, no_ocr, monkeypatch):
    _img(monkeypatch)
    r = await ts.click_element(ToolContext(), "Save")
    assert r.ok and "Save" in r.output and "action:click" in r.output
    acts = [c for c in fake_atspi.calls if c[0] == "act"]
    assert acts[-1][1]["eid"] == "4242/0.0.1"


async def test_click_waits_for_the_screen_instead_of_sleeping(fake_atspi, fake_input, no_ocr, monkeypatch, quick_settle):
    import time

    _img(monkeypatch)
    before = time.monotonic()
    await ts.click_element(ToolContext(), "Save")
    assert len(quick_settle) == 1 and quick_settle[0][0] >= before


async def test_click_element_ambiguous_asks(fake_atspi, fake_input, no_ocr, monkeypatch):
    _img(monkeypatch)
    r = await ts.click_element(ToolContext(), "Delete")
    assert not r.ok and "Several" in r.output and "Row 1" in r.output


async def test_click_element_right_click_uses_input(fake_atspi, fake_input, no_ocr, monkeypatch):
    _img(monkeypatch)
    r = await ts.click_element(ToolContext(), "Open", action="right_click")
    assert r.ok and fake_input.events[-1] == ("click", 150, 75, "right", 1)


async def test_type_into(fake_atspi, fake_input, no_ocr, monkeypatch):
    _img(monkeypatch)
    r = await ts.type_into(ToolContext(), "editor", "new text", submit=True)
    assert r.ok
    act = [c for c in fake_atspi.calls if c[0] == "act"][-1][1]
    assert act["action"] == "set_text" and act["text"] == "new text"
    assert fake_input.events[-1] == ("key", "Return")


async def test_show_marks_then_click_mark(fake_atspi, fake_input, monkeypatch):
    _img(monkeypatch)
    ctx = ToolContext()
    r = await ts.show_marks(ctx)
    assert r.ok and r.image[:4] == b"\x89PNG" and ctx.state["marks"]
    n = next(int(k) for k, m in ctx.state["marks"].items() if m["label"] == "Save")
    r2 = await ts.click_mark(ctx, n)
    assert r2.ok and "Save" in r2.output
    fake_atspi.act_ok = False
    await ts.click_mark(ctx, n)
    assert fake_input.events[-1][:3] == ("click", 840, 75)
    assert not (await ts.click_mark(ctx, 999)).ok


async def test_take_screenshot(tmp_path, monkeypatch):
    _img(monkeypatch)
    r = await ts.take_screenshot(ToolContext(), save_to=str(tmp_path) + "/")
    assert r.ok and r.data["path"].startswith(str(tmp_path)) and r.data["path"].endswith(".png")
    r = await ts.take_screenshot(ToolContext(), save_to=str(tmp_path / "x.png"))
    assert (tmp_path / "x.png").exists()


async def test_look_at_screen_without_question(fake_atspi, monkeypatch):
    _img(monkeypatch)
    r = await ts.look_at_screen(ToolContext())
    assert r.ok and r.image and "interactive elements" in r.output


async def test_wait_for_text(fake_atspi, no_ocr, monkeypatch):
    monkeypatch.setattr(ts.asyncio, "sleep", _nosleep)
    r = await ts.wait_for_text(ToolContext(), "hello world", timeout=1)
    assert r.ok and "appeared" in r.output
    r = await ts.wait_for_text(ToolContext(), "never shows up", timeout=1)
    assert not r.ok and "Timed out" in r.output


def test_describe_change():
    from incanta.perception import atspi
    from perception_fixtures import SNAPSHOT
    a = atspi.Snapshot(True, [atspi.Element.from_dict(d) for d in SNAPSHOT["elements"]])
    b_el = [atspi.Element.from_dict(d) for d in SNAPSHOT["elements"]]
    b_el[3].states = [s for s in b_el[3].states if s != "checked"]
    b_el[2].text = "changed"
    b = atspi.Snapshot(True, b_el)
    msg = ts.describe_change(ts._fingerprint(a), ts._fingerprint(b))
    assert "now reads 'changed'" in msg and "Spell check" in msg
