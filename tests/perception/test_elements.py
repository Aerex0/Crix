from __future__ import annotations

import time

import pytest

from incanta.core.context import ToolContext
from incanta.perception import atspi, elements
from incanta.perception.elements import Element, ElementTable

from elements_fakes import ELEMENTS, WINDOW, FakeHelper, el


@pytest.fixture
def helper(monkeypatch):
    h = FakeHelper()
    atspi.set_client(h)
    monkeypatch.setattr(atspi, "active_window", lambda: WINDOW)
    monkeypatch.setattr(atspi, "enabled", lambda: True)
    yield h
    atspi.set_client(None)


def _el(i, role="push button", name="", rect=(0, 0, 10, 10), states=("enabled",), value=None, layer=""):
    return Element(i, role, name, value, frozenset(states), rect, "app", (1, f"/p/{i}"), layer, rect)


async def test_snapshot_builds_table(helper):
    ctx = ToolContext()
    t = await elements.snapshot(ctx)
    assert t.ok and t.app == "mailer" and t.pid == 4242 and t.window_title == "Compose - Mailer"
    names = [e.name for e in t.elements]
    assert names == ["Send", "Attach", "To", "Encrypt"]  # off-screen row and password field dropped
    send = t.get(1)
    assert send.rect == (800, 60, 80, 30)  # moved by the window origin
    assert send.raw_rect == (700, 10, 80, 30)
    assert send.path == (4242, "/org/a11y/atspi/accessible/10") and send.key == "4242:/org/a11y/atspi/accessible/10"
    assert ctx.state["element_table"] is t and elements.last_table(ctx) is t
    req = helper.calls[-1][1]
    assert req["pid"] == 4242 and req["title"] == "Compose - Mailer" and req["watch"] is True


async def test_ids_stay_stable_across_snapshots(helper):
    ctx = ToolContext()
    first = await elements.snapshot(ctx)
    ids = {e.name: e.id for e in first.elements}
    # "Attach" goes away, a new button arrives in front of the others.
    helper.resp["elements"] = [el(20, "push button", "Discard", (500, 10, 80, 30))] + [
        e for e in ELEMENTS["elements"] if e["n"] != "Attach"
    ]
    second = await elements.snapshot(ctx)
    again = {e.name: e.id for e in second.elements}
    assert again["Send"] == ids["Send"] and again["To"] == ids["To"] and again["Encrypt"] == ids["Encrypt"]
    assert again["Discard"] == max(ids.values()) + 1  # fresh number, never a reused one
    assert second.get(ids["Attach"]) is None
    # Another window: numbering starts over.
    helper.resp["frame"] = dict(helper.resp["frame"], key="4242:/org/a11y/atspi/accessible/999")
    third = await elements.snapshot(ctx)
    assert sorted(e.id for e in third.elements) == list(range(1, len(third.elements) + 1))


async def test_snapshot_errors_never_raise(helper, monkeypatch):
    ctx = ToolContext()
    helper.resp = {"ok": False, "error": "application not on the accessibility bus"}
    t = await elements.snapshot(ctx)
    assert not t.ok and "exposes no accessibility tree" in t.error and t.render().startswith("(no element table")

    def boom(*a, **k):
        raise TimeoutError("accessibility helper timed out")

    helper.request = boom
    t = await elements.snapshot(ctx)
    assert not t.ok and "timed out" in t.error

    monkeypatch.setattr(atspi, "active_window", lambda: None)
    t = await elements.snapshot(ctx)
    assert t.error == "no focused window"

    monkeypatch.setattr(atspi, "enabled", lambda: False)
    assert "disabled" in (await elements.snapshot(ctx)).error


async def test_wrong_process_is_not_offset(helper):
    helper.resp["pid"] = 9999
    t = await elements.snapshot(ToolContext())
    assert t.get(1).rect == (700, 10, 80, 30)


async def test_popup_layer_is_not_clipped(helper):
    helper.resp["elements"].append(el(30, "menu item", "Paste", (790, 590, 100, 20), layer="menu"))
    t = await elements.snapshot(ToolContext())
    paste = next(e for e in t.elements if e.name == "Paste")
    assert paste.rect == (890, 640, 100, 20) and paste.layer == "menu"
    assert t.at(900, 645) is paste


async def test_render_is_compact(helper):
    t = await elements.snapshot(ToolContext())
    out = t.render()
    lines = out.splitlines()
    assert lines[0] == 'window "Compose - Mailer" (mailer) 4 elements'
    assert lines[1] == '#1 button "Send"'
    assert lines[2] == '#2 button "Attach" [disabled]'
    assert lines[3] == '#3 textbox "To" = "ana@example.org" [focused]'
    assert lines[4] == '#4 checkbox "Encrypt" [checked]'
    assert " @" not in out
    assert t.render(coords=True).splitlines()[1] == '#1 button "Send" @840,75'


def test_render_cleans_and_truncates():
    long = "Very long label " * 10
    t = ElementTable([_el(1, name="Se\u200bnd\nnow"), _el(2, name=long), _el(3, role="text", value="x" * 100, states=("editable", "enabled"))],
                     "Win", "app", time.monotonic())
    lines = t.render().splitlines()
    assert lines[1] == '#1 button "Send now"'
    assert len(lines[2]) < 70 and lines[2].endswith('\u2026"')
    assert lines[3].startswith('#3 textbox = "xxx') and lines[3].count("x") < 45


def test_render_dedupes_and_caps_by_priority():
    els = [_el(i, role="table cell", name="same", rect=(0, i * 10, 10, 10)) for i in range(1, 8)]
    els.append(_el(8, role="text", states=("enabled", "editable", "focused"), name="Search"))
    els.append(_el(9, role="menu item", name="Copy", layer="menu"))
    els += [_el(10 + i, name=f"Button {i}") for i in range(20)]
    t = ElementTable(els, "Win", "app", time.monotonic(), truncated=True)
    out = t.render(max_items=6)
    lines = out.splitlines()
    assert len(lines) == 1 + 6 + 1
    assert '#8 textbox "Search" [focused]' in lines and '#9 menu item "Copy" (in menu)' in lines
    assert "repeats hidden" in lines[-1] and "not shown" in lines[-1] and "partial" in lines[-1]
    # Document order is kept among survivors.
    ids = [int(line.split()[0][1:]) for line in lines[1:-1]]
    assert ids == sorted(ids)
    full = t.render(max_items=200)
    assert full.count('cell "same"') == 3 and "4 repeats hidden" in full


def test_at_picks_smallest():
    big = _el(1, role="list item", name="Row", rect=(0, 0, 400, 40))
    small = _el(2, name="Delete", rect=(350, 5, 40, 30))
    t = ElementTable([big, small], "W", "a", 0.0)
    assert t.at(360, 10) is small and t.at(10, 10) is big and t.at(900, 900) is None


async def test_act_rechecks_and_reports(helper):
    ctx = ToolContext()
    seen = []
    ctx.bus.subscribe(lambda ev: seen.append(ev), {"input_posted"})
    await elements.snapshot(ctx)
    res = await elements.act(ctx, 1, "press")
    assert res.ok and res.reason == "action:click"
    cmd, args = helper.calls[-1]
    assert cmd == "el_act" and args["key"].endswith("/10") and args["role"] == "push button"
    assert args["name"] == "Send" and args["rect"] == [700, 10, 80, 30]  # raw toolkit rect, not the moved one
    assert seen and seen[0].data["element"] == 1

    helper.act_resp = {"ok": False, "error": "stale_target", "detail": "name is now 'Sent'"}
    res = await elements.act(ctx, 1, "press")
    assert not res.ok and res.reason == "stale_target" and "Sent" in res.detail


async def test_act_validates_before_calling_helper(helper):
    ctx = ToolContext()
    assert (await elements.act(ctx, 1, "press")).reason == "no_table"
    await elements.snapshot(ctx)
    n = len(helper.calls)
    assert (await elements.act(ctx, 1, "explode")).reason == "bad_action"
    assert (await elements.act(ctx, 99, "press")).reason == "unknown_id"
    assert (await elements.act(ctx, 1, "type", "hi")).reason == "not_editable"
    assert (await elements.act(ctx, 3, "set")).reason == "bad_action"  # set needs text
    assert len(helper.calls) == n
    assert (await elements.act(ctx, 3, "set", "bo@example.org")).ok
    assert helper.calls[-1][1]["text"] == "bo@example.org"


async def test_act_helper_failure(helper):
    ctx = ToolContext()
    await elements.snapshot(ctx)

    def boom(*a, **k):
        raise RuntimeError("helper exited")

    helper.request = boom
    res = await elements.act(ctx, 1, "focus")
    assert not res.ok and res.reason == "unavailable"


async def test_turn_context(helper):
    text = await elements.turn_context(ToolContext(), max_items=2)
    assert text.splitlines()[0].startswith('window "Compose - Mailer"') and len(text.splitlines()) == 4


def test_render_hides_password_fields_and_masks_secrets():
    def mk(i, role, name, value=None, states=("enabled",)):
        return Element(i, role, name, value, frozenset(states), (0, i * 30, 100, 20), "app", (1, f"/a/{i}"))

    table = ElementTable([
        mk(1, "entry", "User", "ana"),
        mk(2, "password text", "Password", "hunter2", ("enabled", "editable")),
        mk(3, "entry", "API key", "sk-or-v1-0123456789abcdefghij", ("enabled", "editable")),
    ], "Login", "app", time.monotonic())
    text = table.render()
    assert "#2" not in text and "hunter2" not in text
    assert "0123456789abcdef" not in text and "#3" in text
    assert "1 private field hidden" in text
    assert table.get(2) is not None  # the gate still sees it
