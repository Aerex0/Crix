"""'again', 'a little more', 'too much', 'no, the other one' from the event history."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from incanta.voice.followups import Adjust, FollowupTracker, Step, is_other_one, parse_adjust, scaled_args


def ev(kind, **data):
    return SimpleNamespace(kind=kind, data=data)


def ran(tracker, name, args, ok=True):
    tracker.on_event(ev("tool_call", name=name, args=args, risk=1))
    tracker.on_event(ev("tool_result", name=name, ok=ok, output="", elapsed=0.01))


@pytest.mark.parametrize("text,scale,reverse,sign", [
    ("again", 1.0, False, 0), ("one more time", 1.0, False, 0), ("more", 1.0, False, 0),
    ("a little more", 0.5, False, 0), ("a bit more please", 0.5, False, 0), ("a lot more", 2.0, False, 0),
    ("less", 1.0, True, 0), ("a little less", 0.5, True, 0), ("too much", 0.5, True, 0),
    ("louder", 1.0, False, 1), ("a bit quieter", 0.5, False, -1), ("and again", 1.0, False, 0),
])
def test_parse_adjust(text, scale, reverse, sign):
    a = parse_adjust(text)
    assert a is not None and (a.scale, a.reverse, a.sign) == (scale, reverse, sign)


@pytest.mark.parametrize("text", ["more tabs please", "open more", "again tomorrow at nine", "less is more"])
def test_parse_adjust_ignores_real_requests(text):
    assert parse_adjust(text) is None


def test_scaled_args():
    vol = Step("change_volume", {"delta": 10})
    assert scaled_args(vol, Adjust()) == {"delta": 10}
    assert scaled_args(vol, Adjust(0.5)) == {"delta": 5}
    assert scaled_args(vol, Adjust(2.0)) == {"delta": 20}
    assert scaled_args(vol, Adjust(1.0, reverse=True)) == {"delta": -10}
    assert scaled_args(Step("change_volume", {"delta": -10}), Adjust(sign=-1, only=frozenset({"change_volume"}))) == {"delta": -10}
    assert scaled_args(Step("change_volume", {"delta": -10}), Adjust(0.5, reverse=True)) == {"delta": 5}
    assert scaled_args(Step("change_brightness", {"delta": 10}), parse_adjust("louder")) is None
    scroll = Step("scroll", {"direction": "down", "amount": 6})
    assert scaled_args(scroll, Adjust(0.5)) == {"direction": "down", "amount": 3}
    assert scaled_args(scroll, Adjust(0.5, reverse=True)) == {"direction": "up", "amount": 3}
    assert scaled_args(Step("scroll", {"direction": "down"}), Adjust()) == {"direction": "down", "amount": 5}
    assert scaled_args(Step("media_control", {"action": "next"}), Adjust()) == {"action": "next"}
    assert scaled_args(Step("media_control", {"action": "next"}), Adjust(reverse=True)) == {"action": "previous"}
    assert scaled_args(Step("media_control", {"action": "pause"}), Adjust()) is None
    assert scaled_args(Step("open_app", {"name": "x"}), Adjust()) is None


def test_tracker_remembers_successful_adjustments_only():
    t = FollowupTracker()
    ran(t, "change_volume", {"delta": 10})
    ran(t, "change_brightness", {"delta": 20}, ok=False)
    assert t.repeat_for("a little more") == ("change_volume", {"delta": 5})
    assert t.repeat_for("open firefox") is None


def test_tracker_window_expires():
    t = FollowupTracker()
    ran(t, "change_volume", {"delta": 10})
    assert t.repeat_for("again", now=t.last_adjust.at + 120) is None


@pytest.mark.parametrize("text", ["no, the other one", "the other one", "not that one", "No. The other one.",
                                  "wrong one", "nope the next one"])
def test_is_other_one(text):
    assert is_other_one(text)


def test_is_other_one_rejects_requests():
    assert not is_other_one("open the other window")


async def test_other_one_walks_the_published_candidates():
    t = FollowupTracker()
    t.on_event(ev("ui_candidates", tool="click_element",
                  args=[{"description": "1/0.1"}, {"description": "1/0.2"}, {"description": "1/0.3"}], chosen=0))
    assert await t.other_for("no, the other one") == ("click_element", {"description": "1/0.2"})
    assert await t.other_for("not that one") == ("click_element", {"description": "1/0.3"})
    assert await t.other_for("the other one") is None


async def test_other_one_asks_the_candidate_provider_for_clicks():
    seen = []

    async def candidates(step, state):
        seen.append((step.args, state))
        return [{"description": "Save"}, {"description": "42/0.1.2"}]

    t = FollowupTracker(candidates)
    ran(t, "click_element", {"description": "Save"})
    got = await t.other_for("no, the other one", {"last_target": {"x": 1, "y": 1}})
    assert got == ("click_element", {"description": "42/0.1.2"})  # the one already tried is skipped
    assert seen[0][1]["last_target"] == {"x": 1, "y": 1}


async def test_replays_do_not_reset_the_ui_history():
    t = FollowupTracker()
    t.on_event(ev("ui_candidates", tool="click_element", args=[{"description": "a"}, {"description": "b"}, {"description": "c"}]))
    step = await t.other_for("the other one")
    t.replaying = True
    ran(t, *step)
    t.replaying = False
    assert await t.other_for("the other one") == ("click_element", {"description": "c"})


async def test_other_one_without_history():
    assert await FollowupTracker().other_for("the other one") is None
