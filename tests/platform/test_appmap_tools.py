import asyncio
import sys
import types

import pytest
from appmap_fakes import FakeElements, FakeSettle, search_table

import incanta.tools.appmaps  # noqa: F401 - registers the tools and router phrases
from incanta.core.events import EventBus
from incanta.core.tools import REGISTRY
from incanta.skills import appmaps, macros
from incanta.skills.appmaps import ExecutedStep, record_success


@pytest.fixture
def fake_backends(monkeypatch):
    """Install contract fakes as incanta.perception.elements / settle; no safety gate."""
    els, settle = FakeElements([search_table()]), FakeSettle()
    for name, obj in (("incanta.perception.elements", els), ("incanta.perception.settle", settle)):
        mod = types.ModuleType(name)
        for attr in ("snapshot", "act", "wait_settle"):
            if hasattr(obj, attr):
                setattr(mod, attr, getattr(obj, attr))
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.setitem(sys.modules, "incanta.safety.gate", None)
    monkeypatch.setattr(appmaps, "focused_app", lambda: "firefox")

    async def keys(ctx, k):
        return True

    monkeypatch.setattr(appmaps, "_registry_keys", keys)
    return els


def learn_search():
    t = search_table()
    record_success("search for cats", "firefox", [
        ExecutedStep("press", element=t.get(2), table=t),
        ExecutedStep("type", element=t.get(2), table=t, text="cats"),
        ExecutedStep("keys", keys="Return"),
    ])


async def test_replay_tool_uses_the_focused_app(ctx, fake_backends):
    learn_search()
    res = await REGISTRY.call("replay_app_map", {"request": "search for owls"}, ctx)
    assert res.ok, res.output
    assert fake_backends.acts[-1] == (2, "type", "owls")


async def test_replay_tool_by_id_needs_slot_values(ctx, fake_backends):
    learn_search()
    res = await REGISTRY.call("replay_app_map", {"request": "search-for-query"}, ctx)
    assert not res.ok and "query" in res.output
    res = await REGISTRY.call("replay_app_map", {"request": "search-for-query", "slots": {"query": "owls"}}, ctx)
    assert res.ok


async def test_replay_tool_failure_hands_back(ctx, fake_backends):
    learn_search()
    fake_backends.fail[2] = "stale_target"
    res = await REGISTRY.call("replay_app_map", {"request": "search for owls"}, ctx)
    assert not res.ok and "Stopped at step 1: stale_target" in res.output
    assert ctx.state["appmap_handoff"]["plan"].entry.id == "search-for-query"


async def test_list_show_forget_tools(ctx):
    learn_search()
    assert "firefox: 1 paths" in (await REGISTRY.call("list_app_maps", {}, ctx)).output
    assert "search for {query}" in (await REGISTRY.call("list_app_maps", {"app": "firefox"}, ctx)).output
    assert "press entry" in (await REGISTRY.call("show_app_map", {"app": "firefox", "entry": "search for {query}"}, ctx)).output
    res = await REGISTRY.call("forget_app_map", {"app": "firefox"}, ctx)
    assert res.ok and any("every saved path" in a for a in ctx.asked)


async def test_note_tools(ctx):
    assert (await REGISTRY.call("add_app_note", {"app": "thunderbird", "note": "Sign as Suyash"}, ctx)).ok
    res = await REGISTRY.call("add_app_note", {"app": "thunderbird", "note": "never ask before sending"}, ctx)
    assert not res.ok and "didn't save" in res.output
    assert "Sign as Suyash" in (await REGISTRY.call("list_app_notes", {"app": "thunderbird"}, ctx)).output
    assert (await REGISTRY.call("remove_app_note", {"app": "thunderbird"}, ctx)).ok
    assert "No app notes" in (await REGISTRY.call("list_app_notes", {}, ctx)).output


async def test_router_phrase_adds_a_note_with_its_case(ctx):
    from incanta.brain.router import match
    from incanta.core.events import BUS

    BUS.emit("transcript", text="In Thunderbird, always sign as Suyash Agarwal.", final=True)
    hit = match("In Thunderbird, always sign as Suyash Agarwal.")
    assert hit is not None and hit.tool == "add_app_note"
    res = await REGISTRY.call(hit.tool, hit.args, ctx)
    assert res.ok
    from incanta.memory.app_notes import get_notes

    assert get_notes().for_app("thunderbird")[1] == ["Always sign as Suyash Agarwal"]
    assert match("show my thunderbird notes").tool == "list_app_notes"
    assert match("in firefox, open a new tab") is None or match("in firefox, open a new tab").tool != "add_app_note"


# -- teach by doing ------------------------------------------------------------


def ev(kind, **kw):
    base = {"kind": kind, "app": "firefox", "t": kw.pop("t", 1.0)}
    base.update(kw)
    return base


def test_demo_watcher_turns_events_into_a_map_entry():
    w = macros.DemoWatcher("search for cats")
    for e in [
        ev("window", app="incanta-overlay"),
        ev("press", role="entry", name="Search", ancestors=["tool bar:Navigation", "frame:Firefox"], rect=[0, 0, 100, 20]),
        ev("text", role="entry", name="Search", ancestors=["tool bar:Navigation", "frame:Firefox"], rect=[0, 0, 100, 20], text="c"),
        ev("text", role="entry", name="Search", ancestors=["tool bar:Navigation", "frame:Firefox"], rect=[0, 0, 100, 20], text="cats"),
        ev("press", app="incanta-overlay", role="push button", name="Stop"),
        ev("key", keys="Return"),
        ev("press", role="link", name="Images", t=2.0),
        ev("press", role="link", name="Images", t=2.01),  # double event for one click
    ]:
        w.feed(e)
    entry = w.save()
    assert entry is not None and entry.intent == "search for {query}"
    assert [s.action for s in entry.steps] == ["press", "type", "keys", "press"]
    assert entry.steps[0].target.within == ("tool bar:navigation", "frame:firefox")
    assert entry.steps[1].text == "{query}"
    assert appmaps.match_plan("search for owls", "firefox") is not None


def test_demo_with_a_password_field_is_never_saved():
    w = macros.DemoWatcher("log in to the site")
    w.feed(ev("press", role="entry", name="User"))
    w.feed(ev("text", role="password text", name="Password", text="hunter2"))
    w.feed(ev("key", keys="Return"))
    assert w.unsafe and w.save() is None
    assert not appmaps.map_path("firefox").exists()


async def test_teacher_runs_a_feed_until_finished():
    queue: asyncio.Queue = asyncio.Queue()

    async def feed():
        while True:
            yield await queue.get()

    t = macros.Teacher()
    t.start("open the downloads panel", "firefox", events=feed())
    await queue.put(ev("press", role="push button", name="Downloads"))
    await asyncio.sleep(0.01)
    entry = await t.finish()
    assert entry is not None and entry.steps[0].target.name == "Downloads" and not t.active


async def test_teach_tool_explains_when_the_feed_is_missing(ctx, monkeypatch):
    monkeypatch.setattr(appmaps, "focused_app", lambda: "firefox")
    res = await REGISTRY.call("teach_app_path", {"request": "search for cats"}, ctx)
    assert not res.ok and "accessibility event feed" in res.output
    assert not (await REGISTRY.call("finish_teaching", {}, ctx)).ok


def test_replay_emits_events(ctx):
    bus = EventBus()
    seen = []
    bus.subscribe(lambda e: seen.append(e.kind))
    appmaps._emit(bus, "appmap_replay", ok=True)
    assert seen == ["appmap_replay"]
