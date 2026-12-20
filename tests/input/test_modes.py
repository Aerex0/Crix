from __future__ import annotations

import pytest

from incanta.core import modes
from incanta.core.context import ToolContext
from incanta.core.events import EventBus
from incanta.core.killswitch import KillSwitch, use_killswitch
from incanta.core.modes import ActionKind, ActMode, authorize, current_mode, enforce, parse_mode_phrase, set_mode


class FakeKeys:
    name = "fake"

    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.armed = 0

    def arm(self, on_signal):
        self.armed += 1
        if not self.ok:
            raise RuntimeError("nothing to bind")
        return "Esc twice (fake)"

    def disarm(self):
        pass


def make_ctx(answer=True, **kw):
    asked = []

    async def confirm(prompt, risk):
        asked.append(prompt)
        return answer

    bus = EventBus()
    events = []
    bus.subscribe(lambda e: events.append(e))
    ctx = ToolContext(confirm_fn=confirm, bus=bus, audit_path=None, **kw)
    ctx.asked = asked  # type: ignore[attr-defined]
    ctx.events = events  # type: ignore[attr-defined]
    return ctx


@pytest.fixture
def stop_key():
    keys = FakeKeys(ok=True)
    use_killswitch(KillSwitch([keys], bus=EventBus()))
    return keys


def test_parse_is_lenient():
    assert ActMode.parse("Dry run") is ActMode.DRY_RUN
    assert ActMode.parse("dry-run") is ActMode.DRY_RUN
    assert ActMode.parse("DRIVE") is ActMode.DRIVE
    assert ActMode.parse("nonsense") is None


@pytest.mark.parametrize(
    "mode,kind,allowed",
    [
        ("background", "element", True),
        ("background", "api", True),
        ("background", "pointer", False),
        ("background", "keys", False),
        ("background", "point", True),
        ("drive", "pointer", True),
        ("drive", "keys", True),
        ("guide", "pointer", False),
        ("guide", "element", False),
        ("guide", "api", False),
        ("guide", "draw", True),
        ("guide", "point", True),
        ("dry_run", "keys", False),
        ("dry_run", "read", True),
    ],
)
def test_enforce_table(mode, kind, allowed):
    assert bool(enforce(mode, kind)) is allowed


def test_refusals_explain_and_hint():
    v = enforce("background", "pointer")
    assert not v and "element" in v.reason and v.escalate is ActMode.DRIVE
    d = enforce("dry_run", "api")
    assert d.simulate and not d.escalate
    g = enforce("guide", "keys")
    assert "never acts" in g.reason


def test_unknown_kind_fails_closed():
    assert not enforce("background", "teleport-the-user")
    assert not enforce("nonsense-mode", "api")


def test_classify_tools():
    assert modes.classify_tool("click_at", "input") is ActionKind.POINTER
    assert modes.classify_tool("press_keys", "input") is ActionKind.KEYS
    assert modes.classify_tool("click_element", "screen") is ActionKind.ELEMENT
    assert modes.classify_tool("set_volume", "audio", 1) is ActionKind.API
    assert modes.classify_tool("list_windows", "desktop", 0) is ActionKind.READ
    assert not modes.enforce_tool("guide", "set_volume", "audio", 1)


def test_current_mode_order(monkeypatch):
    ctx = make_ctx()
    assert current_mode(ctx) is ActMode.BACKGROUND  # config default
    ctx.dry_run = True
    assert current_mode(ctx) is ActMode.DRY_RUN
    ctx.state["act_mode"] = "guide"
    assert current_mode(ctx) is ActMode.GUIDE
    monkeypatch.setenv("INCANTA__MODES__DEFAULT", "drive")
    from incanta import config

    config.reset_config()
    assert current_mode(make_ctx()) is ActMode.DRIVE


def test_drive_needs_a_bound_stop_key():
    use_killswitch(KillSwitch([FakeKeys(ok=False)], bus=EventBus()))
    ctx = make_ctx()
    v = set_mode(ctx, "drive")
    assert not v and "stop key" in v.reason
    assert current_mode(ctx) is ActMode.BACKGROUND


def test_drive_switch_emits_event(stop_key):
    ctx = make_ctx()
    assert set_mode(ctx, "drive")
    assert current_mode(ctx) is ActMode.DRIVE
    ev = [e for e in ctx.events if e.kind == "act_mode"][-1]
    assert ev.data == {"mode": "drive", "previous": "background"}


def test_stop_key_never_bound_under_tests_by_default():
    use_killswitch(None)
    bound, why = modes.stop_key_status()
    assert not bound and "tests" in why


def test_phrases():
    assert parse_mode_phrase("guide me") is ActMode.GUIDE
    assert parse_mode_phrase("Hey Incanta, drive mode.") is ActMode.DRIVE
    assert parse_mode_phrase("dry run") is ActMode.DRY_RUN
    assert parse_mode_phrase("do a dry-run") is ActMode.DRY_RUN
    assert parse_mode_phrase("keep out of my way") is ActMode.BACKGROUND
    assert parse_mode_phrase("guide me through installing docker") is None
    assert parse_mode_phrase("open firefox") is None


def test_router_fast_path_switches_mode():
    from incanta.brain import router

    hit = router.match("switch to guide mode")
    assert hit is not None and hit.tool == "set_act_mode" and hit.args == {"mode": "guide"}
    assert router.match("dry run").args == {"mode": "dry_run"}


async def test_tool_switches_and_refuses(stop_key):
    from incanta.core.tools import REGISTRY

    ctx = make_ctx()
    ok = await REGISTRY.call("set_act_mode", {"mode": "guide"}, ctx)
    assert ok.ok and "Guide" in ok.output and current_mode(ctx) is ActMode.GUIDE
    bad = await REGISTRY.call("set_act_mode", {"mode": "warp"}, ctx)
    assert not bad.ok


async def test_tool_works_in_dry_run():
    from incanta.core.tools import REGISTRY

    ctx = make_ctx(dry_run=True)
    res = await REGISTRY.call("set_act_mode", {"mode": "background"}, ctx)
    assert res.ok and current_mode(ctx) is ActMode.BACKGROUND


async def test_authorize_escalates_once_per_turn(stop_key):
    ctx = make_ctx(answer=True)
    ctx.state["turn_id"] = "t1"
    v = await authorize(ctx, "pointer", what="click Send")
    assert v and v.mode is ActMode.DRIVE and len(ctx.asked) == 1 and "click Send" in ctx.asked[0]
    assert await authorize(ctx, "pointer")
    assert len(ctx.asked) == 1  # asked once for this turn
    ctx.state["turn_id"] = "t2"
    await authorize(ctx, "pointer")
    assert len(ctx.asked) == 2


async def test_authorize_declined_keeps_background(stop_key):
    ctx = make_ctx(answer=False)
    ctx.state["turn_id"] = "t1"
    v = await authorize(ctx, "keys")
    assert not v and "background" in v.reason


async def test_authorize_never_escalates_when_configured(stop_key, monkeypatch):
    monkeypatch.setenv("INCANTA__MODES__ESCALATE", "never")
    from incanta import config

    config.reset_config()
    ctx = make_ctx()
    assert not await authorize(ctx, "pointer")
    assert ctx.asked == []


async def test_authorize_refuses_after_kill(stop_key):
    from incanta.core.killswitch import get_killswitch

    ctx = make_ctx()
    set_mode(ctx, "drive")
    get_killswitch().trigger("test")
    v = await authorize(ctx, "pointer")
    assert not v and "stopped" in v.reason
    assert await authorize(ctx, "read")  # looking is still fine


async def test_authorize_guide_allows_drawing():
    ctx = make_ctx()
    ctx.state["act_mode"] = "guide"
    assert await authorize(ctx, "draw")
    assert not await authorize(ctx, "element")
