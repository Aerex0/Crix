"""XDG desktop portals for input: GlobalShortcuts (stop key) and RemoteDesktop (pointer).

Portal sessions live as long as the D-Bus connection that created them, so
they can't be driven by one-shot ``gdbus call`` processes. A small helper
(``portal_helper.py``) runs under the system Python with ``gi`` (Gio), keeps
one connection open and speaks JSON lines over stdio:

    -> {"id": 1, "op": "bind_shortcut", "shortcut": "incanta-stop", "description": "...", "trigger": "LOGO+Escape"}
    <- {"id": 1, "ok": true, "trigger": "Super+Escape"}
    <- {"event": "activated", "shortcut": "incanta-stop"}
    -> {"id": 2, "op": "rd_start"}                       # RemoteDesktop + ScreenCast (shows a dialog)
    <- {"id": 2, "ok": true, "streams": [{"node": 42, "position": [0, 0], "size": [1920, 1080]}]}
    -> {"id": 3, "op": "rd_motion", "stream": 42, "x": 10.0, "y": 20.0}
    -> {"id": 4, "op": "rd_button", "button": 272, "pressed": true}

RemoteDesktop gives an *absolute* pointer mapped to a screencast stream with no
root and no uinput, which is exact under fractional scaling. It is opt-in
(``input.pointer.backend = "portal"``) because the first start asks the user.
"""

from __future__ import annotations

import itertools
import json
import logging
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger("incanta.input.portal")

HELPER = Path(__file__).with_name("portal_helper.py")

# linux/input-event-codes.h, what NotifyPointerButton expects.
BUTTON_CODES = {"left": 0x110, "right": 0x111, "middle": 0x112}


class PortalError(RuntimeError):
    pass


@dataclass(frozen=True)
class Stream:
    """A screencast stream: which part of the global layout it shows (logical px)."""

    node: int
    x: int
    y: int
    width: int
    height: int

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Stream":
        pos = d.get("position") or [0, 0]
        size = d.get("size") or [0, 0]
        return cls(int(d["node"]), int(pos[0]), int(pos[1]), int(size[0]), int(size[1]))

    def contains(self, x: float, y: float) -> bool:
        return self.x <= x < self.x + self.width and self.y <= y < self.y + self.height


def map_to_stream(x: float, y: float, streams: list[Stream]) -> tuple[int, float, float]:
    """Global logical px -> (stream node, x, y inside that stream).

    Points outside every stream are clamped into the nearest one, so a
    rounding error at a monitor edge never turns into a refused move.
    """
    if not streams:
        raise PortalError("the remote desktop session has no streams")
    for s in streams:
        if s.contains(x, y):
            return s.node, x - s.x, y - s.y

    def dist(s: Stream) -> float:
        cx = min(max(x, s.x), s.x + s.width - 1)
        cy = min(max(y, s.y), s.y + s.height - 1)
        return (cx - x) ** 2 + (cy - y) ** 2

    s = min(streams, key=dist)
    return s.node, min(max(x - s.x, 0.0), s.width - 1.0), min(max(y - s.y, 0.0), s.height - 1.0)


class PortalClient:
    """One helper process; thread-safe request/reply plus pushed events."""

    def __init__(self, argv: list[str] | None = None, spawn: Callable[[list[str]], Any] | None = None,
                 timeout: float = 60.0) -> None:
        self.argv = argv
        self._spawn = spawn or (lambda a: subprocess.Popen(a, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                            stderr=subprocess.DEVNULL, text=True, bufsize=1))
        self.timeout = timeout
        self.proc: Any = None
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._waiting: dict[int, tuple[threading.Event, list[dict[str, Any]]]] = {}
        self._handlers: dict[str, Callable[[dict[str, Any]], None]] = {}
        self.streams: list[Stream] = []

    # -- plumbing --------------------------------------------------------
    def _ensure(self) -> None:
        if self.proc is not None and getattr(self.proc, "poll", lambda: None)() is None:
            return
        argv = self.argv
        if argv is None:
            from incanta.ui.overlay import find_python

            py = find_python()
            if py is None:
                raise PortalError("portals need PyGObject in the system python")
            argv = [py, str(HELPER)]
        self.proc = self._spawn(argv)
        threading.Thread(target=self._read, name="incanta-portal", daemon=True).start()

    def _read(self) -> None:
        for line in self.proc.stdout:
            self.feed(line)
        with self._lock:
            waiting = list(self._waiting.values())
        for ev, box in waiting:
            box.append({"ok": False, "error": "portal helper exited"})
            ev.set()
        handler = self._handlers.get("exit")
        if handler is not None:
            handler({"event": "exit"})

    def feed(self, line: str) -> None:
        """Handle one line from the helper (public for tests)."""
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            return
        if "event" in msg:
            handler = self._handlers.get(str(msg["event"]))
            if handler is not None:
                try:
                    handler(msg)
                except Exception:  # noqa: BLE001
                    log.exception("portal event handler failed")
            return
        with self._lock:
            slot = self._waiting.get(int(msg.get("id", -1)))
        if slot is not None:
            slot[1].append(msg)
            slot[0].set()

    def request(self, op: str, timeout: float | None = None, **args: Any) -> dict[str, Any]:
        self._ensure()
        rid = next(self._ids)
        done, box = threading.Event(), []
        with self._lock:
            self._waiting[rid] = (done, box)
        try:
            self.proc.stdin.write(json.dumps({"id": rid, "op": op, **args}) + "\n")
            self.proc.stdin.flush()
            if not done.wait(self.timeout if timeout is None else timeout):
                raise PortalError(f"portal {op} timed out")
        finally:
            with self._lock:
                self._waiting.pop(rid, None)
        reply = box[0]
        if not reply.get("ok"):
            raise PortalError(str(reply.get("error") or f"portal {op} failed"))
        return reply

    def on(self, event: str, handler: Callable[[dict[str, Any]], None]) -> None:
        self._handlers[event] = handler

    def close(self) -> None:
        if self.proc is not None:
            try:
                self.proc.stdin.close()
                self.proc.terminate()
            except Exception:  # noqa: BLE001
                pass
            self.proc = None

    # -- GlobalShortcuts ---------------------------------------------------
    def bind_shortcut(self, shortcut: str, description: str, trigger: str,
                      on_activated: Callable[[str], None]) -> str:
        """Bind one shortcut; returns the compositor's trigger description ("" if unbound)."""
        self.on("activated", lambda m: on_activated(str(m.get("shortcut", ""))))
        reply = self.request("bind_shortcut", shortcut=shortcut, description=description, trigger=trigger)
        return str(reply.get("trigger", ""))

    def close_shortcuts(self) -> None:
        if self.proc is not None:
            self.request("close_shortcuts", timeout=3)

    # -- RemoteDesktop -------------------------------------------------------
    def rd_start(self) -> list[Stream]:
        reply = self.request("rd_start", timeout=120)
        self.streams = [Stream.from_dict(s) for s in reply.get("streams", [])]
        return self.streams

    def rd_motion(self, x: float, y: float) -> None:
        node, sx, sy = map_to_stream(x, y, self.streams)
        self.request("rd_motion", timeout=2, stream=node, x=float(sx), y=float(sy))

    def rd_button(self, button: str, pressed: bool) -> None:
        self.request("rd_button", timeout=2, button=BUTTON_CODES.get(button, BUTTON_CODES["left"]), pressed=bool(pressed))

    def rd_axis(self, dx: float, dy: float) -> None:
        self.request("rd_axis", timeout=2, dx=float(dx), dy=float(dy))


_client: PortalClient | None = None


def get_portal() -> PortalClient | None:
    """The shared portal client, or None when no system Python can run the helper."""
    global _client
    if _client is None:
        from incanta.ui.overlay import find_python

        if find_python() is None:
            return None
        _client = PortalClient()
    return _client


def set_portal(client: PortalClient | None) -> None:
    global _client
    _client = client
