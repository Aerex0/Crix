import asyncio
from types import SimpleNamespace

import pytest

from incanta.brain.appscope import AppScope
from incanta.core.context import ToolContext
from incanta.core.events import EventBus
from incanta.core.killswitch import KillSwitch, use_killswitch
from incanta.core.modes import STATE_KEY
from incanta.core.tools import ToolRegistry, ToolResult, tool
from incanta.system import files as F
from incanta.tools import files as T


class _Keys:
    name = "fake"

    def arm(self, on_signal):
        return "Esc twice (fake)"

    def disarm(self):
        pass


@pytest.fixture
def fm(monkeypatch, tmp_path):
    use_killswitch(KillSwitch([_Keys()], bus=EventBus()))
    calls, opened = [], []
    reg = ToolRegistry()
    for name in ("focus_window", "press_keys", "type_text", "type_into_element"):
        tool(lambda name=name, **kw: calls.append((name, kw)) or "ok", name=name, category="input", registry=reg)
    folder = tmp_path / "Documents"
    folder.mkdir()
    monkeypatch.setattr(F, "resolve", lambda t: folder)
    monkeypatch.setattr(F, "open_path", lambda p: opened.append(p))
    ctx = ToolContext(mode="trusted")
    ctx.state[STATE_KEY] = "drive"
    ctx.state["tool_registry"] = reg
    state = SimpleNamespace(active=SimpleNamespace(app_id="thunar", focused=True), others=[])

    class Desktop:
        def active_window(self): return state.active
        def list_windows(self): return [state.active, *state.others]

    monkeypatch.setattr("incanta.desktop.get_desktop", lambda: Desktop())
    monkeypatch.setattr("incanta.perception.elements.snapshot",
                        lambda ctx, scope="focused": _table([]))
    return SimpleNamespace(calls=calls, opened=opened, ctx=ctx, folder=folder, state=state, monkeypatch=monkeypatch)


async def _table(elements):
    return SimpleNamespace(ok=True, elements=elements)


def run(fm):
    return asyncio.run(T.open_file(fm.ctx, "documents"))


def test_folder_navigates_the_focused_file_manager(fm):
    res = run(fm)
    assert res.ok and res.output == "Opened Documents in the Thunar window."
    assert fm.calls == [("press_keys", {"keys": "ctrl+l"}), ("type_text", {"text": str(fm.folder), "submit": True})]
    assert fm.opened == []


def test_location_field_is_preferred(fm):
    field = SimpleNamespace(id=7, name="Location", editable=True)
    fm.monkeypatch.setattr("incanta.perception.elements.snapshot", lambda ctx, scope="focused": _table([field]))
    assert run(fm).ok
    assert fm.calls == [("type_into_element", {"element": 7, "text": str(fm.folder), "submit": True})]


def test_named_unfocused_file_manager_is_focused_first(fm):
    fm.state.active = SimpleNamespace(app_id="foot", focused=True)
    fm.state.others = [SimpleNamespace(app_id="thunar", focused=False)]
    fm.ctx.state["app_scope"] = AppScope("thunar", "", "named")
    assert run(fm).ok
    assert fm.calls[0] == ("focus_window", {"query": "thunar"})


def test_no_file_manager_falls_back_to_xdg_open(fm):
    fm.state.active = SimpleNamespace(app_id="foot", focused=True)
    res = run(fm)
    assert res.output == "Opening Documents." and fm.opened == [fm.folder] and fm.calls == []


def test_files_always_use_xdg_open(fm):
    f = fm.folder / "a.txt"
    f.write_text("x")
    fm.monkeypatch.setattr(F, "resolve", lambda t: f)
    asyncio.run(T.open_file(fm.ctx, "a.txt"))
    assert fm.opened == [f] and fm.calls == []


def test_background_mode_refuses_key_presses_instead_of_opening_a_new_window(fm):
    fm.ctx.state.pop(STATE_KEY)
    res = run(fm)
    assert not res.ok and "Cancelled" in res.output
    assert fm.calls == [] and fm.opened == []


def test_is_file_manager():
    assert F.is_file_manager("org.kde.dolphin") and F.is_file_manager("Thunar") and not F.is_file_manager("firefox")
