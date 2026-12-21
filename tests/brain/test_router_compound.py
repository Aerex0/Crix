"""Compound and toggle intents on the fast path."""

from __future__ import annotations

import pytest

from incanta.brain.router import SEQUENCE, match, match_all
from incanta.core.context import ToolContext
from incanta.core.events import EventBus
from incanta.core.tools import Risk, ToolRegistry, tool


@pytest.fixture
def reg(registry: ToolRegistry) -> ToolRegistry:
    calls: list[tuple[str, dict]] = []
    registry.calls = calls  # type: ignore[attr-defined]

    @tool(registry=registry, category="bluetooth", risk=Risk.LOW)
    def bluetooth(on: bool) -> str:
        """BT."""
        calls.append(("bluetooth", {"on": on}))
        return f"Bluetooth {'on' if on else 'off'}."

    @tool(registry=registry, category="bluetooth", risk=Risk.LOW)
    def bluetooth_connect(name: str) -> str:
        """Connect."""
        calls.append(("bluetooth_connect", {"name": name}))
        if name == "speaker":
            raise RuntimeError("no such device")
        return f"Connected to {name}."

    @tool(registry=registry, category="network", risk=Risk.LOW)
    def wifi(ctx: ToolContext, on: bool) -> str:
        """Wifi."""
        calls.append(("wifi", {"on": on}))
        return f"Wi-Fi {'on' if on else 'off'}."

    @tool(registry=registry, category="display", risk=Risk.LOW)
    def night_light(on: bool, temperature: int | None = None) -> str:
        """Night."""
        return "ok"

    @tool(registry=registry, category="display", risk=Risk.LOW)
    def do_not_disturb(on: bool | None = None) -> str:
        """DND."""
        return "ok"

    @tool(registry=registry, category="basics")
    def get_date() -> str:
        """Date."""
        return "Sunday."

    return registry


@pytest.mark.parametrize(
    "text,tool_name,args",
    [
        ("turn on bluetooth", "bluetooth", {"on": True}),
        ("switch the bluetooth off", "bluetooth", {"on": False}),
        ("disable wifi", "wifi", {"on": False}),
        ("wi-fi on", "wifi", {"on": True}),
        ("turn on night light", "night_light", {"on": True}),
        ("do not disturb on", "do_not_disturb", {"on": True}),
        ("what's the date", "get_date", {}),
        ("connect my headphones", "bluetooth_connect", {"name": "headphones"}),
        ("play some music", "media_control", {"action": "play"}),
    ],
)
def test_single_toggles(reg, text, tool_name, args):
    hit = match(text, reg)
    assert hit is not None and hit.tool == tool_name and hit.args == args


def test_compound_two_tools(reg):
    hits = match_all("turn on bluetooth and play music", reg)
    assert [h.tool for h in hits] == ["bluetooth", "media_control"]
    hit = match("Hey Incanta, turn on bluetooth and play music please", reg)
    assert hit.tool == SEQUENCE
    assert hit.args["steps"] == [
        {"tool": "bluetooth", "args": {"on": True}},
        {"tool": "media_control", "args": {"action": "play"}},
    ]
    assert SEQUENCE in reg and not reg.get(SEQUENCE).llm_visible


def test_compound_three_with_commas(reg):
    hits = match_all("turn on bluetooth, connect my headphones and then play music", reg)
    assert [h.tool for h in hits] == ["bluetooth", "bluetooth_connect", "media_control"]


def test_verb_carries_over(reg):
    hits = match_all("turn off wifi and bluetooth", reg)
    assert [(h.tool, h.args) for h in hits] == [("wifi", {"on": False}), ("bluetooth", {"on": False})]


@pytest.mark.parametrize(
    "text",
    [
        "open firefox and search for flights",
        "turn on bluetooth and tell me a joke",
        "play rock and roll",
        "pause and stop",
        "volume up and down",
        "turn on bluetooth and play music and pause and next and mute",  # too many steps
    ],
)
def test_compound_rejects(reg, text):
    assert match(text, reg) is None


async def test_run_steps_executes_in_order(reg):
    hit = match("turn on bluetooth and connect my headphones", reg)
    bus = EventBus()
    seen: list[str] = []
    bus.subscribe(lambda ev: seen.append(ev.data["name"]), {"tool_call"})
    ctx = ToolContext(bus=bus, mode="trusted")
    res = await reg.call(hit.tool, hit.args, ctx)
    assert res.ok
    assert res.output == "Bluetooth on. Connected to headphones."
    assert seen == [SEQUENCE, "bluetooth", "bluetooth_connect"]


async def test_run_steps_partial_failure_reports(reg):
    hit = match("turn on bluetooth and connect my speaker", reg)
    res = await reg.call(hit.tool, hit.args, ToolContext(mode="trusted"))
    assert res.ok and "failed" in res.output and res.output.startswith("Bluetooth on.")


async def test_run_steps_first_failure_falls_back(reg):
    hit = match("connect my speaker and turn on bluetooth", reg)
    res = await reg.call(hit.tool, hit.args, ToolContext(mode="trusted"))
    assert not res.ok
    assert [c[0] for c in reg.calls] == ["bluetooth_connect"]


async def test_run_steps_keeps_step_confirmation(reg):
    hit = match("turn on bluetooth and wifi off", reg)
    asked: list[str] = []

    async def deny(prompt: str, risk: int) -> bool:
        asked.append(prompt)
        return False

    res = await reg.call(hit.tool, hit.args, ToolContext(confirm_fn=deny, mode="careful"))
    assert asked and not res.ok
    assert reg.calls == []


async def test_agent_runs_compound_without_llm(reg):
    from brain_fakes import FakeLLM

    from incanta.brain.agent import IncantaAgent

    llm = FakeLLM([])
    agent = IncantaAgent(ToolContext(mode="trusted", bus=EventBus()), reg, llm)
    out = [s async for s in agent.run_turn("turn on bluetooth and play music")]
    assert llm.seen == []
    assert " ".join(out) == "Bluetooth on. Media play."
