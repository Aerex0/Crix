#!/usr/bin/env python3
"""Portal helper: keeps one D-Bus connection for GlobalShortcuts / RemoteDesktop sessions.

Runs under the system Python (needs PyGObject: gi + Gio); stdlib + gi only.
Protocol: JSON lines on stdin/stdout, see ``incanta.input.portal``.
"""

from __future__ import annotations

import json
import sys
import threading

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

BUS = "org.freedesktop.portal.Desktop"
PATH = "/org/freedesktop/portal/desktop"
GS = "org.freedesktop.portal.GlobalShortcuts"
RD = "org.freedesktop.portal.RemoteDesktop"
SC = "org.freedesktop.portal.ScreenCast"
REQUEST = "org.freedesktop.portal.Request"
SESSION = "org.freedesktop.portal.Session"

conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
sender = conn.get_unique_name().lstrip(":").replace(".", "_")
counter = [0]
sessions: dict[str, str] = {}
out_lock = threading.Lock()


def send(msg: dict) -> None:
    with out_lock:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()


def token() -> str:
    counter[0] += 1
    return f"incanta{counter[0]}"


def portal_call(iface: str, method: str, build, on_done, on_error) -> None:
    """Call a portal method that answers through a Request object's Response signal."""
    tok = token()
    req_path = f"{PATH}/request/{sender}/{tok}"
    sub = [0]

    def on_response(_c, _s, _p, _i, _sig, params, _d):
        conn.signal_unsubscribe(sub[0])
        code, results = params.unpack()
        if code != 0:
            on_error("cancelled by the user" if code == 1 else f"portal answered {code}")
        else:
            on_done(results)

    sub[0] = conn.signal_subscribe(BUS, REQUEST, "Response", req_path, None, Gio.DBusSignalFlags.NO_MATCH_RULE, on_response, None)

    def on_called(c, res, _d):
        try:
            c.call_finish(res)
        except GLib.Error as e:
            conn.signal_unsubscribe(sub[0])
            on_error(e.message)

    conn.call(BUS, PATH, iface, method, build(tok), None, Gio.DBusCallFlags.NONE, -1, None, on_called, None)


def plain_call(iface: str, method: str, params: GLib.Variant) -> None:
    conn.call_sync(BUS, PATH, iface, method, params, None, Gio.DBusCallFlags.NONE, 2000, None)


def create_session(iface: str, key: str, then, fail) -> None:
    def build(tok):
        return GLib.Variant("(a{sv})", ({"handle_token": GLib.Variant("s", tok),
                                         "session_handle_token": GLib.Variant("s", tok)},))

    def done(results):
        sessions[key] = results["session_handle"]
        then(sessions[key])

    portal_call(iface, "CreateSession", build, done, fail)


# -- ops ---------------------------------------------------------------------


def op_bind_shortcut(rid: int, args: dict) -> None:
    sid = args["shortcut"]
    fail = lambda why: send({"id": rid, "ok": False, "error": why})  # noqa: E731

    def bind(session):
        def build(tok):
            shortcut = (sid, {"description": GLib.Variant("s", args.get("description", sid)),
                              "preferred_trigger": GLib.Variant("s", args.get("trigger", ""))})
            return GLib.Variant("(oa(sa{sv})sa{sv})", (session, [shortcut], "", {"handle_token": GLib.Variant("s", tok)}))

        def done(results):
            trigger = ""
            for name, props in results.get("shortcuts", []):
                if name == sid:
                    trigger = props.get("trigger_description", "")
            send({"id": rid, "ok": True, "trigger": trigger})

        portal_call(GS, "BindShortcuts", build, done, fail)

    def on_activated(_c, _s, _p, _i, _sig, params, _d):
        _session, shortcut, _ts, _opts = params.unpack()
        send({"event": "activated", "shortcut": shortcut})

    conn.signal_subscribe(BUS, GS, "Activated", PATH, None, Gio.DBusSignalFlags.NONE, on_activated, None)
    create_session(GS, "gs", bind, fail)


def close_session(key: str) -> None:
    path = sessions.pop(key, None)
    if path:
        try:
            conn.call_sync(BUS, path, SESSION, "Close", None, None, Gio.DBusCallFlags.NONE, 2000, None)
        except GLib.Error:
            pass


def op_close_shortcuts(rid: int, _args: dict) -> None:
    close_session("gs")
    send({"id": rid, "ok": True})


def op_rd_start(rid: int, _args: dict) -> None:
    fail = lambda why: send({"id": rid, "ok": False, "error": why})  # noqa: E731

    def select_devices(session):
        def build(tok):
            return GLib.Variant("(oa{sv})", (session, {"handle_token": GLib.Variant("s", tok),
                                                       "types": GLib.Variant("u", 1 | 2)}))

        portal_call(RD, "SelectDevices", build, lambda _r: select_sources(session), fail)

    def select_sources(session):
        def build(tok):
            return GLib.Variant("(oa{sv})", (session, {"handle_token": GLib.Variant("s", tok),
                                                       "types": GLib.Variant("u", 1),
                                                       "multiple": GLib.Variant("b", True)}))

        portal_call(SC, "SelectSources", build, lambda _r: start(session), fail)

    def start(session):
        def build(tok):
            return GLib.Variant("(osa{sv})", (session, "", {"handle_token": GLib.Variant("s", tok)}))

        def done(results):
            streams = [{"node": node, "position": list(props.get("position", (0, 0))),
                        "size": list(props.get("size", (0, 0)))} for node, props in results.get("streams", [])]
            send({"id": rid, "ok": True, "streams": streams, "devices": results.get("devices", 0)})

        portal_call(RD, "Start", build, done, fail)

    create_session(RD, "rd", select_devices, fail)


def _rd(rid: int, method: str, sig: str, *values) -> None:
    session = sessions.get("rd")
    if not session:
        send({"id": rid, "ok": False, "error": "no remote desktop session"})
        return
    try:
        plain_call(RD, method, GLib.Variant(sig, (session, {}, *values)))
        send({"id": rid, "ok": True})
    except GLib.Error as e:
        send({"id": rid, "ok": False, "error": e.message})


OPS = {
    "bind_shortcut": op_bind_shortcut,
    "close_shortcuts": op_close_shortcuts,
    "rd_start": op_rd_start,
    "rd_motion": lambda rid, a: _rd(rid, "NotifyPointerMotionAbsolute", "(oa{sv}udd)", int(a["stream"]), float(a["x"]), float(a["y"])),
    "rd_button": lambda rid, a: _rd(rid, "NotifyPointerButton", "(oa{sv}iu)", int(a["button"]), 1 if a.get("pressed") else 0),
    "rd_axis": lambda rid, a: _rd(rid, "NotifyPointerAxis", "(oa{sv}dd)", float(a.get("dx", 0)), float(a.get("dy", 0))),
    "rd_stop": lambda rid, a: (close_session("rd"), send({"id": rid, "ok": True})),
}


def handle(line: str) -> bool:
    try:
        msg = json.loads(line)
        rid, op = int(msg.get("id", 0)), str(msg.get("op", ""))
    except (json.JSONDecodeError, ValueError):
        return False
    fn = OPS.get(op)
    if fn is None:
        send({"id": rid, "ok": False, "error": f"unknown op {op}"})
    else:
        try:
            fn(rid, msg)
        except Exception as e:  # noqa: BLE001
            send({"id": rid, "ok": False, "error": f"{type(e).__name__}: {e}"})
    return False


def main() -> int:
    loop = GLib.MainLoop()

    def read_stdin():
        for line in sys.stdin:
            GLib.idle_add(handle, line)
        for key in list(sessions):
            GLib.idle_add(lambda k=key: close_session(k) or False)
        GLib.idle_add(loop.quit)

    threading.Thread(target=read_stdin, daemon=True).start()
    loop.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
