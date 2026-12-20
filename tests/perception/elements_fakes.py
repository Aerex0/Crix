"""Fakes for the element-table tests: a scripted AT-SPI helper and a window."""

from __future__ import annotations

import copy

from incanta.perception import atspi

WINDOW = atspi._Win(100, 50, 800, 600, "mailer", "Compose - Mailer", 4242)


def el(key: int, role: str, name: str, rect, states=("enabled", "sensitive"), value=None, layer=None) -> dict:
    d = {"k": f"4242:/org/a11y/atspi/accessible/{key}", "r": role, "n": name, "s": list(states), "b": list(rect)}
    if value is not None:
        d["v"] = value
    if layer:
        d["l"] = layer
    return d


ELEMENTS = {
    "ok": True,
    "app": "mailer",
    "pid": 4242,
    "toolkit": "GTK",
    # Wayland-style: the toolkit thinks its window sits at 0,0.
    "frame": {"index": 0, "key": "4242:/org/a11y/atspi/accessible/1", "name": "Compose - Mailer", "screen": [0, 0, 800, 600]},
    "method": "collection",
    "truncated": False,
    "ms": 21.0,
    "elements": [
        el(10, "push button", "Send", (700, 10, 80, 30)),
        el(11, "push button", "Attach", (600, 10, 80, 30), states=()),
        el(12, "text", "To", (10, 60, 400, 24), states=("enabled", "sensitive", "editable", "focused"), value="ana@example.org"),
        el(13, "check box", "Encrypt", (10, 100, 120, 24), states=("enabled", "sensitive", "checked")),
        el(14, "list item", "Way off screen", (10, 5000, 100, 20)),
        el(15, "password text", "Secret", (10, 140, 200, 24), states=("enabled", "editable")),
    ],
}


class FakeHelper:
    """Answers the helper commands the element table uses."""

    def __init__(self, resp: dict | None = None) -> None:
        self.resp = copy.deepcopy(resp or ELEMENTS)
        self.act_resp: dict = {"ok": True, "method": "action:click"}
        self.wait_resp: dict = {"ok": True, "changed": False}
        self.calls: list[tuple[str, dict]] = []

    def request(self, cmd, timeout=None, **args):
        self.calls.append((cmd, args))
        if cmd == "elements":
            return copy.deepcopy(self.resp)
        if cmd == "el_act":
            return dict(self.act_resp)
        if cmd == "wait_change":
            return dict(self.wait_resp)
        return {"ok": False, "error": f"unknown cmd {cmd}"}
