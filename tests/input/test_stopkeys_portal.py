from __future__ import annotations

import io
import json

import pytest

from incanta.input import stopkeys
from incanta.input.portal import PortalClient, PortalError, Stream, map_to_stream
from incanta.input.stopkeys import (
    EvdevStopKeys,
    HyprlandStopKeys,
    PortalStopKeys,
    StopKeyError,
    lua_bind,
    parse_event_line,
)


class FakeHypr:
    """Records IPC requests; `binds -j` reflects what was bound."""

    def __init__(self, dialect="lua", accept=True, user_escape=False):
        self.dialect = dialect
        self.accept = accept
        self.sent: list[str] = []
        self.binds: list[dict] = []
        if user_escape:
            self.binds.append({"key": "Escape", "modmask": 0, "description": "", "non_consuming": False})

    def request(self, msg: str) -> str:
        self.sent.append(msg)
        if msg == "j/binds":
            return json.dumps(self.binds)
        if not self.accept:
            return "error"
        ours = [b for b in self.binds if str(b.get("description", "")).startswith("Incanta")]
        if (msg.startswith("repl ") and "hl.bind(" in msg) or msg.startswith("keyword bind"):
            if "Escape\", hl.dsp.event" in msg or msg.startswith("keyword bindnd ,Escape"):
                self.binds.append({"key": "Escape", "modmask": 0, "description": stopkeys.DESC_ESC, "non_consuming": True})
            if "SUPER + Escape" in msg or msg.startswith("keyword bindd SUPER,Escape"):
                self.binds.append({"key": "Escape", "modmask": 64, "description": stopkeys.DESC_STOP})
        elif "remove()" in msg or msg.startswith("keyword unbind"):
            for b in ours:
                self.binds.remove(b)
        return "ok"


def events(*lines):
    return lambda: io.StringIO("".join(line + "\n" for line in lines))


def test_lua_bind_text():
    code = lua_bind()
    assert 'hl.bind("Escape", hl.dsp.event("incanta:esc"), { non_consuming = true' in code
    assert 'hl.bind("SUPER + Escape", hl.dsp.event("incanta:stop")' in code
    assert code.startswith("if __incanta_stop_keys then")  # old binds are removed first
    assert "exec_cmd" in lua_bind(via_exec="/usr/bin/incanta ptt cancel")
    assert "incanta:esc" not in lua_bind(via_exec="incanta ptt cancel")


def test_parse_event_lines():
    assert parse_event_line("custom>>incanta:esc") == "esc"
    assert parse_event_line("custom>>incanta:stop\n") == "stop"
    assert parse_event_line("configreloaded>>") == "reload"
    assert parse_event_line("activewindow>>kitty,x") is None
    assert parse_event_line("custom>>something-else") is None


def test_hyprland_lua_arm_reads_events_and_disarms():
    hypr = FakeHypr("lua")
    seen = []
    keys = HyprlandStopKeys(hypr.request, "lua", open_events=events("activewindow>>a,b", "custom>>incanta:esc",
                                                                       "custom>>incanta:stop"))
    how = keys.arm(seen.append)
    assert how.startswith("Esc twice or Super+Esc")
    keys._reader.join(1)
    assert seen[:2] == ["esc", "stop"]
    keys.disarm()
    assert not [b for b in hypr.binds if stopkeys.ours(b)]
    assert any("remove()" in m for m in hypr.sent)


def test_hyprland_rejected_binds_raise():
    keys = HyprlandStopKeys(FakeHypr("lua", accept=False).request, "lua", open_events=events())
    with pytest.raises(StopKeyError):
        keys.arm(lambda s: None)


def test_hyprland_without_event_socket_falls_back_to_exec():
    hypr = FakeHypr("lua")

    def no_socket():
        raise OSError("nope")

    keys = HyprlandStopKeys(hypr.request, "lua", open_events=no_socket, exec_fallback="/x/incanta ptt cancel")
    assert keys.arm(lambda s: None) == "Super+Esc (hyprland)"
    bind_msg = next(m for m in hypr.sent if "hl.bind(" in m)
    assert 'hl.dsp.exec_cmd("/x/incanta ptt cancel")' in bind_msg and "incanta:esc" not in bind_msg


def test_hyprland_legacy_keeps_users_escape_bind():
    hypr = FakeHypr("legacy", user_escape=True)
    keys = HyprlandStopKeys(hypr.request, "legacy", open_events=events())
    assert keys.arm(lambda s: None) == "Super+Esc (hyprland)"
    assert not any(m.startswith("keyword bindnd ,Escape") for m in hypr.sent)
    keys.disarm()
    assert "keyword unbind ,Escape" not in hypr.sent
    assert any(b["description"] == "" for b in hypr.binds)  # theirs survived


def test_hyprland_legacy_binds_escape_non_consuming():
    hypr = FakeHypr("legacy")
    keys = HyprlandStopKeys(hypr.request, "legacy", open_events=events())
    keys.arm(lambda s: None)
    assert "keyword bindnd ,Escape,Incanta: Esc twice stops,event,incanta:esc" in hypr.sent
    assert "keyword bindd SUPER,Escape,Incanta: stop,event,incanta:stop" in hypr.sent


def test_hyprland_reload_rebinds():
    hypr = FakeHypr("lua")
    keys = HyprlandStopKeys(hypr.request, "lua", open_events=events())
    keys.arm(lambda s: None)
    n = sum("hl.bind(" in m for m in hypr.sent)
    keys.handle_line("configreloaded>>")
    assert sum("hl.bind(" in m for m in hypr.sent) == n + 1


def test_lost_event_socket_signals_lost():
    hypr = FakeHypr("lua")
    seen = []
    keys = HyprlandStopKeys(hypr.request, "lua", open_events=events())
    keys.arm(seen.append)
    keys._reader.join(1)
    assert seen == ["lost"]


class FakePortal:
    def __init__(self, trigger="Super+Escape"):
        self.trigger = trigger
        self.activated = None
        self.closed = False

    def bind_shortcut(self, sid, desc, trigger, on_activated):
        self.activated = on_activated
        return self.trigger

    def close_shortcuts(self):
        self.closed = True


def test_portal_stop_keys():
    portal = FakePortal()
    seen = []
    keys = PortalStopKeys(portal)
    assert keys.arm(seen.append) == "Super+Escape (portal)"
    portal.activated("incanta-stop")
    portal.activated("someone-else")
    assert seen == ["stop"]
    keys.disarm()
    assert portal.closed


def test_portal_unbound_trigger_is_refused():
    with pytest.raises(StopKeyError):
        PortalStopKeys(FakePortal(trigger=" ")).arm(lambda s: None)


def test_evdev_stop_keys(monkeypatch):
    from incanta.input import evdev

    monkeypatch.setattr(evdev, "readable_devices", lambda d=None: [evdev.InputDevice("kbd", evdev.Path("/x"), keyboard=True)])

    class L:
        def __init__(self, devices, on_event):
            self.on_event = on_event

        def start(self):
            return 1

        def stop(self):
            pass

    keys = EvdevStopKeys(listener_factory=L)
    seen = []
    assert "1 keyboard" in keys.arm(seen.append)
    keys.listener.on_event(evdev.UserEvent("esc", 1.0))
    keys.listener.on_event(evdev.UserEvent("key", 1.0))
    assert seen == ["esc"]


def test_evdev_stop_keys_need_a_readable_keyboard(monkeypatch):
    from incanta.input import evdev

    monkeypatch.setattr(evdev, "readable_devices", lambda d=None: [])
    with pytest.raises(StopKeyError, match="input"):
        EvdevStopKeys().arm(lambda s: None)


# -- portal client -------------------------------------------------------------


def test_map_to_stream_multi_monitor():
    streams = [Stream(41, 0, 0, 1920, 1080), Stream(42, 1920, 0, 2560, 1440)]
    assert map_to_stream(100, 100, streams) == (41, 100, 100)
    assert map_to_stream(2000, 50, streams) == (42, 80, 50)
    node, x, y = map_to_stream(5000, -20, streams)  # off-screen: clamped into the nearest
    assert node == 42 and x == 2559 and y == 0
    with pytest.raises(PortalError):
        map_to_stream(0, 0, [])


class FakeProc:
    """Pretends to be the helper: answers each request line synchronously."""

    def __init__(self, replies):
        self.replies = replies
        self.client = None
        self.stdout = iter(())
        self.written = []

        class In:
            def write(_, s):
                msg = json.loads(s)
                self.written.append(msg)
                reply = dict(self.replies.get(msg["op"], {"ok": True}))
                reply["id"] = msg["id"]
                for ev in reply.pop("events", []):
                    self.client.feed(json.dumps(ev))
                self.client.feed(json.dumps(reply))

            def flush(_):
                pass

            def close(_):
                pass

        self.stdin = In()

    def poll(self):
        return None

    def terminate(self):
        pass


def make_client(replies):
    proc = FakeProc(replies)
    client = PortalClient(argv=["x"], spawn=lambda argv: proc, timeout=1)
    proc.client = client
    client.proc = proc
    return client, proc


def test_portal_client_bind_and_activation():
    client, proc = make_client({"bind_shortcut": {"ok": True, "trigger": "Super+Escape"}})
    hits = []
    assert client.bind_shortcut("incanta-stop", "Stop", "LOGO+Escape", hits.append) == "Super+Escape"
    client.feed(json.dumps({"event": "activated", "shortcut": "incanta-stop"}))
    assert hits == ["incanta-stop"]
    assert proc.written[0]["trigger"] == "LOGO+Escape"


def test_portal_client_errors_raise():
    client, _ = make_client({"rd_start": {"ok": False, "error": "cancelled by the user"}})
    with pytest.raises(PortalError, match="cancelled"):
        client.rd_start()


def test_portal_client_remote_desktop_motion():
    client, proc = make_client({"rd_start": {"ok": True, "streams": [
        {"node": 7, "position": [0, 0], "size": [1920, 1080]},
        {"node": 8, "position": [1920, 0], "size": [1280, 720]},
    ]}})
    assert [s.node for s in client.rd_start()] == [7, 8]
    client.rd_motion(2000, 30)
    client.rd_button("right", True)
    motion, button = proc.written[1], proc.written[2]
    assert motion["op"] == "rd_motion" and motion["stream"] == 8 and motion["x"] == 80.0
    assert button["button"] == 0x111 and button["pressed"] is True
