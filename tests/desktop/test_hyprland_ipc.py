"""Hyprland adapter logic with a fake IPC (no real socket)."""

import json

import pytest

from incanta.desktop.generic import CommandError
from incanta.desktop.hyprland import HyprlandAdapter

CLIENTS = [
    {"address": "0xa", "mapped": True, "class": "foot", "title": "fish", "workspace": {"id": 1, "name": "1"},
     "at": [0, 0], "size": [960, 1080], "focusHistoryID": 1, "pid": 1},
    {"address": "0xb", "mapped": True, "class": "firefox", "title": "Mozilla Firefox", "workspace": {"id": 2, "name": "2"},
     "at": [0, 0], "size": [1920, 1080], "focusHistoryID": 0, "pid": 2},
    {"address": "0xc", "mapped": False, "class": "ghost", "title": "", "workspace": {"id": 1, "name": "1"}},
]


class FakeHypr(HyprlandAdapter):
    def __init__(self, dialect):
        super().__init__(signature="test", dialect=dialect)
        self.sent = []

    def request(self, msg, timeout=2.0):
        self.sent.append(msg)
        if msg == "j/clients":
            return json.dumps(CLIENTS)
        if msg == "j/activewindow":
            return json.dumps(CLIENTS[1])
        if msg == "j/activeworkspace":
            return json.dumps({"id": 2, "name": "2"})
        if msg == "j/monitors":
            return json.dumps([{"name": "eDP-1", "width": 1920, "height": 1080, "x": 0, "y": 0, "scale": 1,
                                "focused": True, "reserved": [60, 10, 10, 10]}])
        if msg == "repl return 1":
            return "1"
        if msg.startswith("/dispatch"):
            return "ok"
        return ""


def test_list_and_active():
    h = FakeHypr("lua")
    wins = h.list_windows()
    assert [w.id for w in wins] == ["0xb", "0xa"]  # unmapped dropped, recent first
    assert wins[0].focused and not wins[1].focused
    assert h.active_window().app_id == "firefox"
    assert h.find_windows("firefox")[0].id == "0xb"


def test_lua_dispatch_syntax():
    h = FakeHypr("lua")
    w = h.list_windows()[1]
    h.focus_window(w)
    h.move_window_to_workspace(w, 3)
    h.set_floating(w, True)
    h.resize_window(w, 800, 600)
    h.move_cursor(10, 20)
    h.switch_workspace(4)
    d = [m for m in h.sent if m.startswith("/dispatch")]
    assert d[0] == '/dispatch hl.dsp.focus({ window = "address:0xa" })'
    assert d[1] == '/dispatch hl.dsp.window.move({ workspace = "3", follow = false, window = "address:0xa" })'
    assert d[2] == '/dispatch hl.dsp.window.float({ action = "on", window = "address:0xa" })'
    assert d[3] == '/dispatch hl.dsp.window.resize({ x = 800, y = 600, relative = false, window = "address:0xa" })'
    assert d[4] == "/dispatch hl.dsp.cursor.move({ x = 10, y = 20 })"
    assert d[5] == '/dispatch hl.dsp.focus({ workspace = "4" })'


def test_legacy_dispatch_syntax():
    h = FakeHypr("legacy")
    w = h.list_windows()[1]
    h.focus_window(w)
    h.close_window(w)
    h.move_window(w, 5, 6)
    h.move_cursor(1, 2)
    h.launch("firefox --new-window")
    d = [m for m in h.sent if m.startswith("/dispatch")]
    assert d == ["/dispatch focuswindow address:0xa", "/dispatch closewindow address:0xa",
                 "/dispatch movewindowpixel exact 5 6,address:0xa", "/dispatch movecursor 1 2",
                 "/dispatch exec firefox --new-window"]


def test_dialect_autodetect():
    h = FakeHypr(None)
    assert h.dialect == "lua"


def test_dispatch_error_raises():
    h = FakeHypr("lua")
    h.request = lambda msg, timeout=2.0: "error: no such window"
    with pytest.raises(CommandError, match="no such window"):
        h.dispatch("x", "y")


def test_work_area_uses_reserved():
    h = FakeHypr("lua")
    mon = h.monitors()[0]
    assert h.work_area(mon) == (60, 10, 1850, 1060)
    assert h.current_workspace() == 2
