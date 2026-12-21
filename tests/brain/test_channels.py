"""Channel planning and learned preferences."""

from __future__ import annotations

import pytest

from incanta.brain import channels as ch
from incanta.brain.channels import ChannelKind as K
from incanta.core.context import ToolContext
from incanta.core.events import EventBus
from incanta.core.tools import Risk, ToolRegistry, tool


@pytest.fixture
def reg(registry: ToolRegistry) -> ToolRegistry:
    @tool(registry=registry, category="bluetooth", risk=Risk.LOW)
    def bluetooth(on: bool) -> str:
        """BT."""
        return "ok"

    @tool(registry=registry, category="bluetooth", risk=Risk.LOW)
    def bluetooth_connect(name: str) -> str:
        """BT connect."""
        return "ok"

    @tool(registry=registry, category="screen", risk=Risk.LOW)
    def click_element(name: str) -> str:
        """Click."""
        return "ok"

    @tool(registry=registry, category="screen")
    def list_ui_elements() -> str:
        """List."""
        return "ok"

    @tool(registry=registry, category="apps", risk=Risk.LOW)
    def browser_click(label: str) -> str:
        """Click in page."""
        return "ok"

    return registry


@pytest.fixture
def store(tmp_path) -> ch.PreferenceStore:
    return ch.PreferenceStore(tmp_path / "channels.json")


def kinds(plan):
    return [c.kind for c in plan]


def test_fast_path_first(reg, store):
    plan = ch.plan_channels("turn on bluetooth and play music", registry=reg, store=store)
    assert kinds(plan)[0] is K.FAST_PATH
    assert plan[0].tools == ("bluetooth", "media_control")
    assert kinds(plan)[-2:] == [K.ACCESSIBILITY, K.PIXELS]


def test_system_api_before_ui(reg, store):
    plan = ch.plan_channels("connect my sony buds over bluetooth", registry=reg, store=store)
    assert kinds(plan)[:1] == [K.SYSTEM_API]
    assert "bluetooth_connect" in plan[0].tools


def test_browser_intent_gets_app_api(reg, store, monkeypatch):
    import incanta.tools.apps as apps

    monkeypatch.setattr(apps, "cached_endpoint", lambda: None)
    plan = ch.plan_channels("click compose in gmail", registry=reg, store=store, app="brave-browser")
    app = next(c for c in plan if c.kind is K.APP_API)
    assert "browser_status" in app.tools
    monkeypatch.setattr(apps, "cached_endpoint", lambda: apps.Endpoint(9222, "Brave"))
    plan = ch.plan_channels("click compose in gmail", registry=reg, store=store, app="brave-browser")
    app = next(c for c in plan if c.kind is K.APP_API)
    assert "browser_click" in app.tools


def test_url_scheme_and_file_manager(reg, store):
    plan = ch.plan_channels("open my daily note in obsidian", registry=reg, store=store)
    assert any(c.kind is K.APP_API and c.tools == ("open_uri",) for c in plan)
    plan = ch.plan_channels("show the report in the file manager", registry=reg, store=store)
    assert any(c.kind is K.APP_API and "reveal_file" in c.tools for c in plan)


def test_unknown_intent_falls_to_ui(reg, store):
    assert kinds(ch.plan_channels("press the blue thing", registry=reg, store=store)) == [K.ACCESSIBILITY, K.PIXELS]


def test_interrupt_plan(reg, store):
    assert kinds(ch.plan_channels("stop", registry=reg, store=store)) == [K.FAST_PATH]


def test_learning_promotes_and_demotes(reg, store):
    intent = "press the blue thing"
    store.record("gimp", intent, K.PIXELS, True, 3000)
    plan = ch.plan_channels(intent, registry=reg, store=store, app="gimp")
    assert plan[0].kind is K.PIXELS and plan[0].learned
    store.record("gimp", intent, K.ACCESSIBILITY, False)
    store.record("gimp", intent, K.ACCESSIBILITY, False)
    assert kinds(ch.plan_channels(intent, registry=reg, store=store, app="gimp")) == [K.PIXELS, K.ACCESSIBILITY]


def test_store_persists_and_generalises(tmp_path):
    p = tmp_path / "c.json"
    s = ch.PreferenceStore(p)
    s.record("Thunderbird", "click Send please", K.ACCESSIBILITY, True, 800)
    s2 = ch.PreferenceStore(p)
    assert s2.preferred("thunderbird", "click send") is K.ACCESSIBILITY
    # an unseen intent in the same app uses the app-wide record
    assert s2.preferred("thunderbird", "archive this mail") is K.ACCESSIBILITY
    assert s2.preferred("gimp", "click send") is None


def test_store_caps_keys(tmp_path):
    s = ch.PreferenceStore(tmp_path / "c.json")
    s.MAX_KEYS = 5
    for i in range(10):
        s.record(None, f"word{chr(97 + i)} thing", K.SYSTEM_API, True)
    assert len(s._load()) <= 5


def test_intent_key_and_app_key():
    assert ch.intent_key("Hey Incanta, click the 'Send' button please") == "click button"
    assert ch.intent_key("set volume to 40") == "set volume"
    assert ch.app_key("brave-browser") == "brave"
    assert ch.app_key("org.gnome.Nautilus") == "nautilus"
    assert ch.app_key(None) == "*"


def test_channel_of_tool(reg):
    assert ch.channel_of_tool("click_element", reg) is K.ACCESSIBILITY
    assert ch.channel_of_tool("click_mark", reg) is K.PIXELS
    assert ch.channel_of_tool("browser_click", reg) is K.APP_API
    assert ch.channel_of_tool("bluetooth", reg) is K.SYSTEM_API
    assert ch.channel_of_tool("type_text", reg) is None
    assert ch.channel_of_tool("run_steps", reg) is K.FAST_PATH


async def test_learner_records_from_events(reg, store):
    bus = EventBus()
    learner = ch.ChannelLearner(bus, store, app_fn=lambda: "thunderbird", registry=reg).attach()
    bus.emit("transcript", text="click send", final=True)
    await reg.call("list_ui_elements", {}, ToolContext(bus=bus, mode="trusted"))  # read-only: ignored

    async def yes(prompt, risk):
        return True

    # pressing "Send" passes the safety gate's confirm first
    await reg.call("click_element", {"name": "Send"}, ToolContext(bus=bus, mode="trusted", confirm_fn=yes))
    assert store.preferred("thunderbird", "click send") is K.ACCESSIBILITY
    assert "pixels" not in store.stats("thunderbird", "click send")
    learner.detach()
    bus.emit("transcript", text="something else", final=True)
    assert learner.intent == "click send"


def test_hint_and_describe(reg, store):
    hint = ch.channel_hint("connect my buds over bluetooth", registry=reg, store=store)
    assert hint.startswith("Best channel for this request: system api")
    text = ch.describe_plan(ch.plan_channels("turn on bluetooth", registry=reg, store=store))
    assert text.splitlines()[1].startswith("1. fast_path")
    assert len(ch.PROMPT_SNIPPET) < 600


def test_active_app_from_ctx():
    ctx = ToolContext()
    assert ch.active_app(ctx) is None
    ctx.state["active_window"] = {"class": "firefox"}
    assert ch.active_app(ctx) == "firefox"
