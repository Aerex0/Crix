"""Shared fixture data for perception tests."""

from __future__ import annotations
import copy
import pytest
from incanta.perception import atspi

SNAPSHOT = {
    "ok": True,
    "app": "gedit",
    "pid": 4242,
    "toolkit": "gtk",
    "ms": 12.5,
    "truncated": False,
    # Wayland-style: the toolkit thinks its frame is at 0,0.
    "frames": [{"index": 0, "role": "frame", "name": "notes.txt - gedit", "screen": [0, 0, 800, 600], "window": [0, 0, 800, 600]}],
    "elements": [
        {"id": "4242/0.0.1", "role": "push button", "name": "Save", "states": ["enabled", "sensitive", "showing", "visible", "focusable"],
         "bbox": [700, 10, 80, 30], "actions": ["click"], "app": "gedit", "pid": 4242, "frame": 0, "depth": 3},
        {"id": "4242/0.0.2", "role": "push button", "name": "Open", "states": ["enabled", "sensitive", "showing", "visible", "focusable"],
         "bbox": [10, 10, 80, 30], "actions": ["click"], "app": "gedit", "pid": 4242, "frame": 0, "depth": 3},
        {"id": "4242/0.1.0", "role": "text", "name": "", "states": ["enabled", "sensitive", "showing", "visible", "editable", "focused"],
         "bbox": [0, 50, 800, 500], "actions": [], "text": "hello world", "app": "gedit", "pid": 4242, "frame": 0, "depth": 3},
        {"id": "4242/0.2.0", "role": "check box", "name": "Spell check", "states": ["enabled", "sensitive", "showing", "visible", "checked"],
         "bbox": [10, 560, 120, 24], "actions": ["click"], "app": "gedit", "pid": 4242, "frame": 0, "depth": 3},
        {"id": "4242/0.3.0.1", "role": "push button", "name": "Delete", "context": "Row 1", "states": ["enabled", "showing"],
         "bbox": [600, 100, 60, 20], "actions": ["click"], "app": "gedit", "pid": 4242, "frame": 0, "depth": 5},
        {"id": "4242/0.3.1.1", "role": "push button", "name": "Delete", "context": "Row 2", "states": ["enabled", "showing"],
         "bbox": [600, 130, 60, 20], "actions": ["click"], "app": "gedit", "pid": 4242, "frame": 0, "depth": 5},
        # Entirely outside the window: must be clipped away.
        {"id": "4242/0.4.0", "role": "list item", "name": "Offscreen row", "states": ["enabled", "showing"],
         "bbox": [10, 5000, 100, 20], "actions": ["click"], "app": "gedit", "pid": 4242, "frame": 0, "depth": 4},
    ],
}


class FakeClient:
    def __init__(self, snapshot=None, act_ok=True):
        self.snapshot = copy.deepcopy(snapshot or SNAPSHOT)
        self.act_ok = act_ok
        self.calls: list[tuple[str, dict]] = []

    def request(self, cmd, timeout=None, **args):
        self.calls.append((cmd, args))
        if cmd == "ping":
            return {"ok": True}
        if cmd == "apps":
            return {"ok": True, "apps": [{"name": "gedit", "pid": 4242, "frames": []}]}
        if cmd == "snapshot":
            return copy.deepcopy(self.snapshot)
        if cmd == "act":
            if self.act_ok:
                return {"ok": True, "method": f"action:{args['action']}"}
            return {"ok": False, "error": "no suitable AT-SPI action"}
        return {"ok": False, "error": "unknown"}


class FakeInput:
    def __init__(self):
        self.events: list[tuple] = []

    def click(self, x=None, y=None, button="left", count=1):
        self.events.append(("click", x, y, button, count))

    def type_text(self, text):
        self.events.append(("type", text))

    def key(self, combo):
        self.events.append(("key", combo))

    def move(self, x, y):
        self.events.append(("move", x, y))


WINDOW = atspi._Win(100, 50, 800, 600, "gedit", "notes.txt - gedit", 4242)
