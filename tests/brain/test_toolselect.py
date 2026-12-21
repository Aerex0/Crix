import pytest

from incanta.brain.toolselect import ToolSelector, match_categories
from incanta.core.context import ToolContext
from incanta.core.events import EventBus
from incanta.core.tools import ToolRegistry, tool

CATS = {"basics", "desktop", "shell", "audio", "media", "files", "screen", "web", "reminders", "mcp:github",
        "apps", "modes", "skills"}


@pytest.mark.parametrize(
    "text,expected",
    [
        ("turn the volume down", {"audio"}),
        ("play the next song", {"media"}),
        ("find the pdf I downloaded yesterday", {"files"}),
        ("click the send button", {"screen"}),
        ("remind me in 10 minutes to stretch", {"reminders"}),
        ("open my github issues", {"mcp:github"}),
        ("switch to the inbox tab in the browser", {"apps"}),
        ("go to drive mode", {"modes"}),
        ("just show me how", {"modes"}),
        ("press element 12", {"screen"}),
        ("forget that saved path", {"skills"}),
        ("hello there", set()),
    ],
)
def test_match_categories(text, expected):
    assert expected <= match_categories(text, CATS)
    if not expected:
        assert match_categories(text, CATS) == set()


@pytest.fixture
def reg():
    r = ToolRegistry()
    for name, cat in [("get_time", "basics"), ("open_app", "desktop"), ("run_command", "shell"),
                      ("set_volume", "audio"), ("media_control", "media"), ("find_files", "files")]:
        tool(lambda: "ok", name=name, category=cat, registry=r)
    from incanta.brain import toolselect

    r.register(toolselect.REGISTRY.get("load_tools"))
    return r


def names(schemas):
    return {s["function"]["name"] for s in schemas}


def test_core_plus_matched_plus_loader(reg):
    sel = ToolSelector(reg)
    ctx = ToolContext(bus=EventBus(), audit_path=None)
    sel.begin_turn("set the volume to 20", ctx)
    got = names(sel.schemas(ctx))
    assert {"get_time", "open_app", "run_command", "set_volume", "load_tools"} <= got
    assert "find_files" not in got and "media_control" not in got
    loader = next(s for s in sel.schemas(ctx) if s["function"]["name"] == "load_tools")
    assert "files" in loader["function"]["description"] and "media" in loader["function"]["description"]


async def test_load_tools_adds_categories(reg):
    sel = ToolSelector(reg)
    ctx = ToolContext(bus=EventBus(), audit_path=None)
    sel.begin_turn("hello", ctx)
    assert "find_files" not in names(sel.schemas(ctx))
    res = await reg.call("load_tools", {"categories": ["files", "nope"]}, ctx)
    assert "find_files" in res.output and "Unknown: nope" in res.output
    assert "find_files" in names(sel.schemas(ctx))


def test_used_categories_stick_for_follow_ups(reg):
    sel = ToolSelector(reg)
    ctx = ToolContext(bus=EventBus(), audit_path=None)
    sel.begin_turn("play music", ctx)
    sel.note_used("media_control")
    sel.begin_turn("a bit more", ctx)  # follow-up with no keywords
    assert "media_control" in names(sel.schemas(ctx))


def test_all_mode_sends_everything(reg, monkeypatch):
    sel = ToolSelector(reg)
    sel.mode = "all"
    ctx = ToolContext(bus=EventBus(), audit_path=None)
    sel.begin_turn("hi", ctx)
    assert names(sel.schemas(ctx)) == {"get_time", "open_app", "run_command", "set_volume", "media_control", "find_files"}
