"""Every way to act passes the acting mode and the safety gate first.

Four paths can touch the desktop: REGISTRY.call, streamed screen-mode lines,
the element tools and app map replay. Each is driven here with a gate that
refuses everything and with a fired kill switch; nothing may run in either case.
"""

from __future__ import annotations

import time

import pytest
from appmap_fakes import FakeElements, FakeSettle, search_table

import incanta.tools.elements as te
from incanta.brain.dispatch import Dispatcher, LineResult
from incanta.brain.lines import parse_line
from incanta.core import killswitch, modes
from incanta.core.context import ToolContext
from incanta.core.events import EventBus
from incanta.core.tools import REGISTRY, Risk, ToolRegistry, tool
from incanta.perception import elements as el_mod
from incanta.perception.elements import Element, ElementTable
from incanta.safety import gate
from incanta.skills import appmaps
from incanta.skills.appmaps import ExecutedStep, match_plan, record_success, replay


@pytest.fixture
def refuse_all(monkeypatch):
    seen: list = []

    def check(action, ctx, target=None, *, table=None):
        seen.append(action)
        return gate.deny("test gate refuses everything", "test")

    monkeypatch.setattr(gate, "check", check)
    return seen


@pytest.fixture
def driving(monkeypatch):
    monkeypatch.setattr(modes, "_stop_key_probe", lambda: (True, "test"))

    async def yes(prompt, risk):
        return True

    return ToolContext(bus=EventBus(), confirm_fn=yes, mode="trusted", state={"act_mode": "drive"})


@pytest.fixture
def killed():
    sw = killswitch.KillSwitch()
    sw.stopped, sw.reason = True, "test"
    killswitch.use_killswitch(sw)
    yield sw
    killswitch.use_killswitch(None)


# -- the four paths --------------------------------------------------------------


async def via_registry(ctx) -> bool:
    ran = []
    reg = ToolRegistry()

    @tool(registry=reg, risk=Risk.LOW, category="shell")
    def run_command(command: str) -> str:
        """Run."""
        ran.append(command)
        return "ok"

    await reg.call("run_command", {"command": "rm -rf ~"}, ctx)
    return bool(ran)


class _Exec:
    def __init__(self):
        self.ran = []

    def target(self, cmd):
        return None

    async def execute(self, cmd, ctx):
        self.ran.append(cmd.raw)
        return LineResult(True)


async def via_lines(ctx) -> bool:
    ex = _Exec()
    d = Dispatcher(ctx, ex)
    d.submit(parse_line("click 10 10"))
    await d.finish()
    return bool(ex.ran)


def _table() -> ElementTable:
    send = Element(1, "push button", "Send", None, frozenset({"enabled"}), (0, 0, 50, 20), "mailer", (1, "/a/1"))
    return ElementTable([send], "Mail", "mailer", time.monotonic())


async def via_element_tool(ctx, monkeypatch) -> bool:
    acted = []

    async def act(ctx, el_id, action, text=None):
        acted.append(el_id)
        return el_mod.ActResult(True, "press")

    async def table(ctx):
        return _table()

    monkeypatch.setattr(te, "_table", table)
    monkeypatch.setattr(el_mod, "act", act)
    await REGISTRY.call("press_element", {"element": 1}, ctx)
    return bool(acted)


async def via_appmap(ctx) -> bool:
    t = search_table()
    record_success("search for cats", "firefox", [
        ExecutedStep("press", element=t.get(2), table=t),
        ExecutedStep("type", element=t.get(2), table=t, text="cats"),
    ])
    plan = match_plan("search for owls", "firefox")
    assert plan is not None
    els = FakeElements([t])
    await replay(ctx, plan, elements=els, settle=FakeSettle(), record_outcome=False)
    return bool(els.acts)


PATHS = ["registry", "lines", "element_tool", "appmap"]


async def _run(path: str, ctx, monkeypatch) -> bool:
    if path == "registry":
        return await via_registry(ctx)
    if path == "lines":
        return await via_lines(ctx)
    if path == "element_tool":
        return await via_element_tool(ctx, monkeypatch)
    return await via_appmap(ctx)


@pytest.mark.parametrize("path", PATHS)
async def test_each_path_runs_when_both_checks_pass(path, driving, monkeypatch):
    monkeypatch.setattr(gate, "check", lambda *a, **k: gate.allow("ok"))
    assert await _run(path, driving, monkeypatch)


@pytest.mark.parametrize("path", PATHS)
async def test_each_path_asks_the_gate_and_stops_on_deny(path, driving, refuse_all, monkeypatch):
    assert not await _run(path, driving, monkeypatch)
    assert refuse_all, "the gate was never asked"


@pytest.mark.parametrize("path", PATHS)
async def test_each_path_stops_on_the_kill_switch_before_the_gate(path, driving, refuse_all, killed, monkeypatch):
    assert not await _run(path, driving, monkeypatch)
    assert refuse_all == []


async def test_guide_mode_blocks_lines_and_tools(driving, monkeypatch):
    monkeypatch.setattr(gate, "check", lambda *a, **k: gate.allow("ok"))
    driving.state["act_mode"] = "guide"
    for path in PATHS:
        assert not await _run(path, driving, monkeypatch), path
    assert appmaps  # imported for its tools


async def test_real_gate_refuses_typing_rm_rf_into_a_terminal(driving):
    reg = ToolRegistry()
    typed = []

    @tool(registry=reg, risk=Risk.LOW, category="input")
    def type_text(text: str) -> str:
        """Type."""
        typed.append(text)
        return "ok"

    term = Element(1, "terminal", "", None, frozenset({"enabled", "focused"}), (0, 0, 800, 600), "kitty", (1, "/t"))
    driving.state["focused_element"] = term
    res = await reg.call("type_text", {"text": "rm -rf ~\n"}, driving)
    assert not res.ok and typed == []
