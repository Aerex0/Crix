"""Sway (and other i3-IPC wlroots compositors) adapter via ``swaymsg``."""

from __future__ import annotations

import os
import shlex
from collections.abc import Iterator
from typing import Any

from incanta.desktop.base import DesktopAdapter, Monitor, Window
from incanta.desktop.generic import (
    CommandError,
    lock_session,
    run,
    run_json,
    spawn_detached,
    which,
)


def _walk(node: dict[str, Any], workspace: str | None = None) -> Iterator[tuple[dict[str, Any], str | None]]:
    if node.get("type") == "workspace":
        workspace = node.get("name")
    for child in node.get("nodes", []) + node.get("floating_nodes", []):
        yield from _walk(child, workspace)
    if node.get("type") in {"con", "floating_con"} and (node.get("pid") or node.get("app_id") or node.get("window_properties")):
        if not node.get("nodes"):
            yield node, workspace


def _ws(name: str | None) -> str | int | None:
    if name is None:
        return None
    return int(name) if name.isdigit() else name


def parse_tree(tree: dict[str, Any]) -> list[Window]:
    wins: list[Window] = []
    for node, ws in _walk(tree):
        if ws == "__i3_scratch":
            continue
        props = node.get("window_properties") or {}
        rect = node.get("rect") or {}
        wins.append(
            Window(
                id=str(node.get("id")),
                title=node.get("name") or props.get("title") or "",
                app_id=(node.get("app_id") or props.get("class") or props.get("instance") or "").lower(),
                workspace=_ws(ws),
                pid=node.get("pid"),
                focused=bool(node.get("focused")),
                x=int(rect.get("x", 0)),
                y=int(rect.get("y", 0)),
                width=int(rect.get("width", 0)),
                height=int(rect.get("height", 0)),
                floating=node.get("type") == "floating_con",
                fullscreen=bool(node.get("fullscreen_mode")),
                extra={"shell": node.get("shell"), "visible": node.get("visible")},
            )
        )
    return wins


def parse_outputs(outputs: list[dict[str, Any]]) -> list[Monitor]:
    mons = []
    for o in outputs:
        if not o.get("active", True):
            continue
        r = o.get("rect") or {}
        mons.append(
            Monitor(
                name=o.get("name", "?"),
                width=int(r.get("width", 0)),
                height=int(r.get("height", 0)),
                x=int(r.get("x", 0)),
                y=int(r.get("y", 0)),
                scale=float(o.get("scale") or 1.0),
                focused=bool(o.get("focused")),
            )
        )
    return mons


class SwayAdapter(DesktopAdapter):
    name = "sway"

    @classmethod
    def detect(cls) -> bool:
        return bool(os.environ.get("SWAYSOCK")) or "sway" in os.environ.get("XDG_CURRENT_DESKTOP", "").lower()

    def msg(self, *args: str) -> str:
        return run(["swaymsg", *args])

    def cmd(self, command: str) -> None:
        res = run_json(["swaymsg", "-r", command])
        for r in res if isinstance(res, list) else [res]:
            if isinstance(r, dict) and not r.get("success", True):
                raise CommandError(f"sway: {r.get('error', 'command failed')}")

    def _crit(self, w: Window) -> str:
        return f"[con_id={w.id}]"

    def list_windows(self) -> list[Window]:
        return parse_tree(run_json(["swaymsg", "-r", "-t", "get_tree"]))

    def active_window(self) -> Window | None:
        return next((w for w in self.list_windows() if w.focused), None)

    def focus_window(self, window: Window) -> None:
        self.cmd(f"{self._crit(window)} focus")

    def close_window(self, window: Window) -> None:
        self.cmd(f"{self._crit(window)} kill")

    def move_window_to_workspace(self, window: Window, workspace: str | int) -> None:
        self.cmd(f"{self._crit(window)} move container to workspace {workspace}")

    def set_fullscreen(self, window: Window, on: bool = True) -> None:
        self.cmd(f"{self._crit(window)} fullscreen {'enable' if on else 'disable'}")

    def set_floating(self, window: Window, on: bool = True) -> None:
        self.cmd(f"{self._crit(window)} floating {'enable' if on else 'disable'}")

    def resize_window(self, window: Window, width: int, height: int) -> None:
        self.cmd(f"{self._crit(window)} resize set width {int(width)} px height {int(height)} px")

    def move_window(self, window: Window, x: int, y: int) -> None:
        self.cmd(f"{self._crit(window)} move absolute position {int(x)} {int(y)}")

    def list_workspaces(self) -> list[dict[str, Any]]:
        return [
            {"id": _ws(w.get("name")), "name": w.get("name"), "monitor": w.get("output"), "focused": bool(w.get("focused")), "visible": w.get("visible")}
            for w in run_json(["swaymsg", "-r", "-t", "get_workspaces"])
        ]

    def current_workspace(self) -> str | int | None:
        return next((w["id"] for w in self.list_workspaces() if w["focused"]), None)

    def switch_workspace(self, workspace: str | int) -> None:
        self.cmd(f"workspace {workspace}")

    def monitors(self) -> list[Monitor]:
        return parse_outputs(run_json(["swaymsg", "-r", "-t", "get_outputs"]))

    def move_cursor(self, x: int, y: int) -> None:
        self.cmd(f"seat - cursor set {int(x)} {int(y)}")

    def lock_screen(self) -> None:
        from incanta.config import get_config

        if not get_config().get("desktop.lock_command") and which("swaylock"):
            spawn_detached(["swaylock", "-f"])
            return
        lock_session()

    def launch(self, command: str) -> None:
        try:
            self.cmd(f"exec {command}")
        except CommandError:
            spawn_detached(shlex.split(command))
