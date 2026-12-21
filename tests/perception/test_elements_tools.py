from __future__ import annotations

import pytest

import incanta.tools.elements as te
from incanta.core.context import ToolContext
from incanta.core.tools import REGISTRY, Risk
from incanta.perception import atspi
from incanta.perception.settle import Settle
from incanta.tools import TOOL_MODULES

from elements_fakes import WINDOW, FakeHelper, el


@pytest.fixture
def helper(monkeypatch):
    h = FakeHelper()
    h.resp["elements"].append(el(16, "push button", "Delete draft", (300, 10, 80, 30)))
    atspi.set_client(h)
    monkeypatch.setattr(atspi, "active_window", lambda: WINDOW)
    monkeypatch.setattr(atspi, "enabled", lambda: True)
    yield h
    atspi.set_client(None)


@pytest.fixture
def settled(monkeypatch):
    calls = []

    async def fake(ctx, since, timeout=2.0):
        calls.append((since, timeout))
        return calls_result[0]

    calls_result = [Settle(True, 60, "atspi", "object:children-changed")]
    monkeypatch.setattr(te, "wait_settle", fake)
    return calls_result


def _approve():
    async def yes(prompt, risk):
        return True

    return ToolContext(confirm_fn=yes)


def test_registered_with_risks():
    assert "elements" in TOOL_MODULES
    expect = {"ui_elements": Risk.SAFE, "press_element": Risk.LOW, "type_into_element": Risk.LOW, "focus_element": Risk.LOW}
    for name, risk in expect.items():
        spec = REGISTRY.get(name)
        assert spec.risk == risk and spec.category == "screen", name
    assert REGISTRY.get("press_element").parameters["properties"]["element"]["type"] == "integer"


def test_parse_id():
    assert te._parse_id(12) == 12 and te._parse_id("12") == 12 and te._parse_id(" #7 ") == 7
    assert te._parse_id("send") is None and te._parse_id(True) is None


async def test_ui_elements(helper):
    ctx = ToolContext()
    r = await REGISTRY.call("ui_elements", {}, ctx)
    assert r.ok and r.output.splitlines()[1] == '#1 button "Send"' and r.data["count"] == 5
    helper.resp = {"ok": False, "error": "application not on the accessibility bus"}
    r = await REGISTRY.call("ui_elements", {"app": "brave"}, ctx)
    assert not r.ok and "show_marks" in r.output and helper.calls[-1][1]["app"] == "brave"


async def test_press_reports_settle(helper, settled):
    ctx = _approve()
    await REGISTRY.call("ui_elements", {}, ctx)
    r = await REGISTRY.call("press_element", {"element": "#1"}, ctx)
    assert r.ok and r.output.startswith('#1 push button "Send": done (action:click); screen reacted after 60 ms')
    settled[0] = Settle(False, 1500, "atspi")
    r = await REGISTRY.call("press_element", {"element": 1}, ctx)
    assert r.ok and "nothing changed" in r.output and "may not have worked" in r.output


async def test_press_snapshots_when_no_table(helper, settled):
    r = await REGISTRY.call("press_element", {"element": 4}, ToolContext())
    assert r.ok and "Encrypt" in r.output
    assert [c for c, _ in helper.calls] == ["elements", "el_act"]


async def test_stale_and_unknown(helper, settled):
    ctx = _approve()
    await REGISTRY.call("ui_elements", {}, ctx)
    helper.act_resp = {"ok": False, "error": "stale_target", "detail": "moved to [10, 300, 80, 30]"}
    r = await REGISTRY.call("press_element", {"element": 1}, ctx)
    assert not r.ok and "changed since the table" in r.output and r.data["reason"] == "stale_target"
    r = await REGISTRY.call("press_element", {"element": 77}, ctx)
    assert not r.ok and "no #77" in r.output
    r = await REGISTRY.call("press_element", {"element": "send"}, ctx)
    assert not r.ok and "not an element number" in r.output


async def test_risky_press_asks_first(helper, settled):
    ctx = ToolContext()  # default confirm declines
    await REGISTRY.call("ui_elements", {}, ctx)
    r = await REGISTRY.call("press_element", {"element": 5}, ctx)
    assert not r.ok and "Cancelled" in r.output
    assert "el_act" not in [c for c, _ in helper.calls]
    ok_ctx = _approve()
    await REGISTRY.call("ui_elements", {}, ok_ctx)
    assert (await REGISTRY.call("press_element", {"element": 5}, ok_ctx)).ok


async def test_safety_gate_is_used_when_present(helper, settled, monkeypatch):
    import sys
    import types

    seen = {}
    gate = types.ModuleType("incanta.safety.gate")

    def check(call, ctx, target=None):
        seen["target"] = target
        return types.SimpleNamespace(decision="deny", reason="sending mail needs the user")

    gate.check = check
    monkeypatch.setitem(sys.modules, "incanta.safety.gate", gate)
    import incanta.safety as safety_pkg

    monkeypatch.setattr(safety_pkg, "gate", gate, raising=False)
    ctx = ToolContext()
    await REGISTRY.call("ui_elements", {}, ctx)
    r = await REGISTRY.call("press_element", {"element": 1}, ctx)
    assert not r.ok and "sending mail needs the user" in r.output
    assert seen["target"].name == "Send"


async def test_type_into_element(helper, settled, monkeypatch):
    ctx = ToolContext()
    await REGISTRY.call("ui_elements", {}, ctx)
    r = await REGISTRY.call("type_into_element", {"element": 3, "text": "bo@example.org"}, ctx)
    assert r.ok and helper.calls[-1][1]["action"] == "set"
    await REGISTRY.call("type_into_element", {"element": 3, "text": "!", "replace": False}, ctx)
    assert helper.calls[-1][1]["action"] == "type"
    r = await REGISTRY.call("type_into_element", {"element": 1, "text": "x"}, ctx)
    assert not r.ok and "not a text field" in r.output

    keys = []
    import incanta.input as inp_mod

    monkeypatch.setattr(inp_mod, "get_input", lambda: type("I", (), {"key": lambda self, k: keys.append(k)})())
    settled[0] = Settle(False, 1500, "atspi")
    r = await REGISTRY.call("type_into_element", {"element": 3, "text": "q", "submit": True}, ctx)
    assert r.ok and keys == ["Return"] and "Enter did not seem to submit" in r.output


async def test_focus_element(helper, settled):
    ctx = ToolContext()
    await REGISTRY.call("ui_elements", {}, ctx)
    r = await REGISTRY.call("focus_element", {"element": 3}, ctx)
    assert r.ok and helper.calls[-1][1]["action"] == "focus"


async def test_dry_run_does_not_act(helper, settled):
    ctx = ToolContext(dry_run=True)
    await REGISTRY.call("ui_elements", {}, ctx)
    r = await REGISTRY.call("press_element", {"element": 1}, ctx)
    assert r.ok and "dry-run" in r.output and "el_act" not in [c for c, _ in helper.calls]
