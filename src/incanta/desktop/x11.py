"""X11 adapter (any EWMH window manager) via wmctrl, xdotool/xprop and xrandr."""

from __future__ import annotations

import os
import re
from typing import Any

from incanta.desktop.base import DesktopAdapter, Monitor, NotSupported, Window
from incanta.desktop.generic import (
    CommandError,
    lock_session,
    parse_xrandr_listmonitors,
    run,
    which,
)

_WMCTRL_LINE = re.compile(
    r"^(0x[0-9a-fA-F]+)\s+(-?\d+)\s+(\d+)\s+(-?\d+)\s+(-?\d+)\s+(\d+)\s+(\d+)\s+(\S+)\s+(\S+)\s?(.*)$"
)


def parse_wmctrl(text: str, active_id: int | None = None) -> list[Window]:
    """Parse ``wmctrl -lpGx`` output."""
    wins: list[Window] = []
    for line in text.splitlines():
        m = _WMCTRL_LINE.match(line)
        if not m:
            continue
        wid, desk, pid, x, y, w, h, wm_class, _host, title = m.groups()
        desk_i = int(desk)
        if desk_i < 0 and wm_class.lower() in {"n/a", "desktop_window.nautilus"}:
            continue
        app = wm_class.split(".")[-1] if "." in wm_class else wm_class
        wins.append(
            Window(
                id=wid,
                title=title,
                app_id=app.lower(),
                workspace=desk_i + 1 if desk_i >= 0 else "sticky",
                pid=int(pid) or None,
                focused=active_id is not None and int(wid, 16) == active_id,
                x=int(x),
                y=int(y),
                width=int(w),
                height=int(h),
                extra={"wm_class": wm_class},
            )
        )
    return wins


def parse_wmctrl_desktops(text: str) -> list[dict[str, Any]]:
    out = []
    for line in text.splitlines():
        parts = line.split(None, 9)
        if len(parts) < 2:
            continue
        idx = int(parts[0])
        name = parts[-1] if len(parts) >= 10 else str(idx + 1)
        out.append({"id": idx + 1, "name": name, "focused": parts[1] == "*"})
    return out


class X11Adapter(DesktopAdapter):
    name = "x11"

    @classmethod
    def detect(cls) -> bool:
        st = os.environ.get("XDG_SESSION_TYPE", "").lower()
        return st == "x11" or (bool(os.environ.get("DISPLAY")) and not os.environ.get("WAYLAND_DISPLAY") and st != "wayland")

    def _need(self, binary: str) -> None:
        if not which(binary):
            raise NotSupported(f"`{binary}` is required for window control on X11 (install the {binary} package)")

    def _active_id(self) -> int | None:
        try:
            if which("xdotool"):
                return int(run(["xdotool", "getactivewindow"]).strip())
            if which("xprop"):
                m = re.search(r"window id # (0x[0-9a-f]+)", run(["xprop", "-root", "_NET_ACTIVE_WINDOW"]))
                return int(m.group(1), 16) if m else None
        except (CommandError, ValueError):
            return None
        return None

    def list_windows(self) -> list[Window]:
        self._need("wmctrl")
        return parse_wmctrl(run(["wmctrl", "-lpGx"]), self._active_id())

    def active_window(self) -> Window | None:
        return next((w for w in self.list_windows() if w.focused), None)

    def focus_window(self, window: Window) -> None:
        self._need("wmctrl")
        run(["wmctrl", "-ia", window.id])

    def close_window(self, window: Window) -> None:
        self._need("wmctrl")
        run(["wmctrl", "-ic", window.id])

    def move_window_to_workspace(self, window: Window, workspace: str | int) -> None:
        self._need("wmctrl")
        run(["wmctrl", "-ir", window.id, "-t", str(self._ws_index(workspace))])

    def set_fullscreen(self, window: Window, on: bool = True) -> None:
        self._need("wmctrl")
        run(["wmctrl", "-ir", window.id, "-b", f"{'add' if on else 'remove'},fullscreen"])

    def resize_window(self, window: Window, width: int, height: int) -> None:
        self._need("wmctrl")
        run(["wmctrl", "-ir", window.id, "-b", "remove,maximized_vert,maximized_horz"])
        run(["wmctrl", "-ir", window.id, "-e", f"0,-1,-1,{int(width)},{int(height)}"])

    def move_window(self, window: Window, x: int, y: int) -> None:
        self._need("wmctrl")
        run(["wmctrl", "-ir", window.id, "-b", "remove,maximized_vert,maximized_horz"])
        run(["wmctrl", "-ir", window.id, "-e", f"0,{int(x)},{int(y)},-1,-1"])

    def list_workspaces(self) -> list[dict[str, Any]]:
        self._need("wmctrl")
        return parse_wmctrl_desktops(run(["wmctrl", "-d"]))

    def current_workspace(self) -> str | int | None:
        try:
            return next((w["id"] for w in self.list_workspaces() if w["focused"]), None)
        except (NotSupported, CommandError):
            return None

    def _ws_index(self, workspace: str | int) -> int:
        if isinstance(workspace, int) or str(workspace).isdigit():
            return int(workspace) - 1
        for w in self.list_workspaces():
            if str(w["name"]).lower() == str(workspace).lower():
                return int(w["id"]) - 1
        raise NotSupported(f"no workspace named {workspace!r}")

    def switch_workspace(self, workspace: str | int) -> None:
        self._need("wmctrl")
        run(["wmctrl", "-s", str(self._ws_index(workspace))])

    def monitors(self) -> list[Monitor]:
        self._need("xrandr")
        return parse_xrandr_listmonitors(run(["xrandr", "--listmonitors"]))

    def move_cursor(self, x: int, y: int) -> None:
        self._need("xdotool")
        run(["xdotool", "mousemove", str(int(x)), str(int(y))])

    def lock_screen(self) -> None:
        lock_session()
