"""Spoken progress lines: only for slow turns, rate limited, never over speech."""

from __future__ import annotations

from types import SimpleNamespace

from incanta.voice.narration import Narrator, phrase_for


def ev(kind, **data):
    return SimpleNamespace(kind=kind, data=data)


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def call(tool, **args):
    return ev("tool_call", name=tool, args=args)


def test_phrases():
    assert phrase_for("tool_call", {"name": "open_app", "args": {"name": "Settings"}}) == "Opening Settings"
    assert phrase_for("tool_call", {"name": "click_element", "args": {"description": "Wi-Fi"}}) == "Clicking Wi-Fi"
    assert phrase_for("tool_call", {"name": "click_element", "args": {"description": "1234/0.2.1"}}) == "Clicking"
    assert phrase_for("tool_call", {"name": "get_time", "args": {}}) is None
    assert phrase_for("line_dispatched", {"verb": "click", "args": ["Send"]}) == "Clicking Send"
    assert phrase_for("line_dispatched", {"verb": "wait"}) is None
    long = phrase_for("tool_call", {"name": "open_app", "args": {"name": "an extremely long application name here"}})
    assert len(long) < 40


def make(**kw):
    said, clock = [], Clock()
    busy = kw.pop("busy", False)
    n = Narrator(said.append, lambda: busy, clock=clock, **kw)
    return n, said, clock


def test_quiet_for_fast_turns():
    n, said, clock = make()
    n.start_turn()
    clock.t += 0.2
    n.on_event(call("open_app", name="Firefox"))
    assert said == []


def test_rate_limited_and_capped():
    n, said, clock = make(min_gap_s=3.0, max_per_turn=2)
    n.start_turn()
    for i in range(8):
        clock.t += 1.5
        n.on_event(call("open_app", name=f"App{i}"))
    assert len(said) == 2
    assert said[0] == "Opening App0"


def test_off_and_outside_turns():
    n, said, clock = make(enabled=False)
    n.start_turn()
    clock.t += 5
    n.on_event(call("open_app", name="x"))
    n2, said2, clock2 = make()
    clock2.t += 5
    n2.on_event(call("open_app", name="x"))  # no turn running
    assert said == [] and said2 == []


def test_skips_while_speaking():
    n, said, clock = make(busy=True)
    n.start_turn()
    clock.t += 5
    n.on_event(call("open_app", name="x"))
    assert said == []


def test_generic_line_once_for_slow_quiet_tools():
    n, said, clock = make(min_gap_s=0.0, slow_s=8.0)
    n.start_turn()
    clock.t += 9
    n.on_event(call("list_ui_elements"))
    n.on_event(call("list_ui_elements"))
    assert said == ["Still working on it"]
