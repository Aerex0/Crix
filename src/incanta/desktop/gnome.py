"""GNOME Shell (Mutter) adapter.

``org.gnome.Shell.Eval`` is locked down since GNOME 41, so window control uses
the *Window Calls* extension (https://extensions.gnome.org/extension/4724/window-calls/)
when it is installed: D-Bus ``org.gnome.Shell.Extensions.Windows`` on
``/org/gnome/Shell/Extensions/Windows``.

Without the extension Incanta degrades gracefully:
  * windows: ``wmctrl`` (sees Xwayland windows only) when available,
  * the *active* window can still be closed / maximised / tiled with
    GNOME's own keyboard shortcuts (alt+F4, super+Up, super+Left/Right),
  * workspaces: the user's ``switch-to-workspace-N`` keybinding from gsettings,
  * monitors: ``org.gnome.Mutter.DisplayConfig.GetCurrentState``.
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any

from incanta.desktop.base import DesktopAdapter, Monitor, NotSupported, Window
from incanta.desktop.generic import CommandError, lock_session, run, which

log = logging.getLogger("incanta.desktop.gnome")

WC_DEST = "org.gnome.Shell"
WC_PATH = "/org/gnome/Shell/Extensions/Windows"
WC_IFACE = "org.gnome.Shell.Extensions.Windows"

INSTALL_HINT = (
    "install the 'Window Calls' GNOME extension (extensions.gnome.org/extension/4724) "
    "so Incanta can see and control every window"
)

_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}


def gvariant_unescape(body: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            if nxt == "u" and i + 6 <= len(body):
                out.append(chr(int(body[i + 2 : i + 6], 16)))
                i += 6
                continue
            if nxt == "U" and i + 10 <= len(body):
                out.append(chr(int(body[i + 2 : i + 10], 16)))
                i += 10
                continue
            out.append(_ESCAPES.get(nxt, nxt))
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def parse_gdbus_string(text: str) -> str:
    """Extract the single string from gdbus output like ``('...',)``."""
    t = text.strip()
    m = re.match(r"^\(\s*(['\"])(.*)\1\s*,?\s*\)$", t, re.DOTALL)
    if not m:
        raise CommandError(f"unexpected gdbus reply: {t[:80]}")
    return gvariant_unescape(m.group(2))


def parse_window_calls(items: list[dict[str, Any]]) -> list[Window]:
    wins = []
    for d in items:
        if d.get("window_type", 0) not in (0, None):  # 0 = NORMAL; skip menus, docks, tooltips
            continue
        wins.append(
            Window(
                id=str(d.get("id")),
                title=d.get("title") or "",
                app_id=(d.get("wm_class") or d.get("wm_class_instance") or "").lower(),
                workspace=(d["workspace"] + 1) if isinstance(d.get("workspace"), int) and d["workspace"] >= 0 else None,
                pid=d.get("pid") or None,
                focused=bool(d.get("focus") or d.get("has_focus")),
                x=int(d.get("x") or 0),
                y=int(d.get("y") or 0),
                width=int(d.get("width") or 0),
                height=int(d.get("height") or 0),
                fullscreen=bool(d.get("fullscreen")),
                extra={"maximized": d.get("maximized"), "in_current_workspace": d.get("in_current_workspace"), "monitor": d.get("monitor")},
            )
        )
    return wins


_LOGICAL = re.compile(
    r"\((-?\d+),\s*(-?\d+),\s*([\d.]+),\s*(?:uint32\s+)?(\d+),\s*(true|false),\s*\[\('([^']+)'"
)
_MON = re.compile(r"\(\('([^']+)',\s*'[^']*',\s*'[^']*',\s*'[^']*'\),\s*\[")
_MODE = re.compile(r"\('[^']*',\s*(\d+),\s*(\d+),\s*[\d.]+,\s*[\d.]+,\s*\[[^\]]*\],\s*\{([^{}]*)\}\)")


def parse_display_config(text: str) -> list[Monitor]:
    """Parse ``org.gnome.Mutter.DisplayConfig.GetCurrentState`` gdbus output."""
    modes: dict[str, tuple[int, int]] = {}
    heads = list(_MON.finditer(text))
    for i, mm in enumerate(heads):
        segment = text[mm.end() : heads[i + 1].start() if i + 1 < len(heads) else len(text)]
        for mode in _MODE.finditer(segment):
            if "'is-current': <true>" in mode.group(3):
                modes[mm.group(1)] = (int(mode.group(1)), int(mode.group(2)))
                break
    layout_physical = "'layout-mode': <uint32 2>" in text
    mons: list[Monitor] = []
    for lm in _LOGICAL.finditer(text):
        x, y, scale, transform, primary, connector = lm.groups()
        if connector not in modes:
            continue
        w, h = modes[connector]
        if int(transform) % 2 == 1:
            w, h = h, w
        s = float(scale)
        if not layout_physical:
            w, h = round(w / s), round(h / s)
        mons.append(Monitor(name=connector, width=w, height=h, x=int(x), y=int(y), scale=s, focused=primary == "true"))
    return mons


def gsettings_accel_to_combo(accel: str) -> str:
    """'<Super><Shift>Home' -> 'super+shift+Home'."""
    mods = re.findall(r"<(\w+)>", accel)
    key = re.sub(r"<\w+>", "", accel)
    mapped = [{"primary": "ctrl", "control": "ctrl"}.get(m.lower(), m.lower()) for m in mods]
    return "+".join(mapped + [key])


class GnomeAdapter(DesktopAdapter):
    name = "gnome"

    def __init__(self) -> None:
        self._has_wc: bool | None = None

    @classmethod
    def detect(cls) -> bool:
        cur = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
        return "gnome" in cur or "unity" in cur or os.environ.get("DESKTOP_SESSION", "").lower().startswith("gnome")

    # D-Bus ---------------------------------------------------------------
    def _gdbus(self, dest: str, path: str, method: str, *args: str, timeout: float = 3) -> str:
        return run(
            ["gdbus", "call", "--session", "--dest", dest, "--object-path", path, "--method", method, *args],
            timeout=timeout,
        )

    def _wc(self, method: str, *args: Any) -> str:
        return self._gdbus(WC_DEST, WC_PATH, f"{WC_IFACE}.{method}", *(str(a) for a in args))

    @property
    def has_window_calls(self) -> bool:
        if self._has_wc is None:
            try:
                self._wc("List")
                self._has_wc = True
            except CommandError:
                self._has_wc = False
        return self._has_wc

    def _keys(self, combo: str) -> None:
        from incanta.input import get_input

        get_input().key(combo)

    @staticmethod
    def _placeholder(w: Window) -> bool:
        return bool(w.extra.get("placeholder"))

    # Windows ---------------------------------------------------------------
    def list_windows(self) -> list[Window]:
        if self.has_window_calls:
            items = json.loads(parse_gdbus_string(self._wc("List")))
            for d in items:
                if "title" not in d:
                    try:
                        d["title"] = parse_gdbus_string(self._wc("GetTitle", d["id"]))
                    except CommandError:
                        d["title"] = ""
            return parse_window_calls(items)
        if which("wmctrl") and os.environ.get("DISPLAY"):
            from incanta.desktop.x11 import X11Adapter

            wins = X11Adapter().list_windows()
            for w in wins:
                w.extra["xwayland_only"] = True
            return wins
        raise NotSupported(f"GNOME doesn't let apps list windows by default: {INSTALL_HINT}")

    def active_window(self) -> Window | None:
        if self.has_window_calls:
            return next((w for w in self.list_windows() if w.focused), None)
        # Keyboard shortcuts still act on the focused window.
        return Window(id="active", title="", app_id="active window", focused=True, extra={"placeholder": True})

    def focus_window(self, window: Window) -> None:
        if self._placeholder(window):
            return
        if self.has_window_calls:
            self._wc("Activate", window.id)
        elif window.extra.get("xwayland_only"):
            run(["wmctrl", "-ia", window.id])
        else:
            raise NotSupported(f"can't focus windows on GNOME: {INSTALL_HINT}")

    def close_window(self, window: Window) -> None:
        if self._placeholder(window):
            self._keys("alt+F4")
        elif self.has_window_calls:
            self._wc("Close", window.id)
        elif window.extra.get("xwayland_only"):
            run(["wmctrl", "-ic", window.id])
        else:
            raise NotSupported(INSTALL_HINT)

    def move_window_to_workspace(self, window: Window, workspace: str | int) -> None:
        if not str(workspace).isdigit():
            raise NotSupported("GNOME workspaces are numbered; say a number")
        if self.has_window_calls and not self._placeholder(window):
            self._wc("MoveToWorkspace", window.id, int(workspace) - 1)
            return
        combo = self._ws_binding("move-to-workspace", int(workspace))
        self._keys(combo)

    def set_fullscreen(self, window: Window, on: bool = True) -> None:
        # Window Calls has no fullscreen call; maximise is the closest GNOME-native action.
        if self.has_window_calls and not self._placeholder(window):
            self._wc("Maximize" if on else "Unmaximize", window.id)
        else:
            self._keys("super+Up" if on else "super+Down")

    def resize_window(self, window: Window, width: int, height: int) -> None:
        if not self.has_window_calls or self._placeholder(window):
            raise NotSupported(f"resizing needs the Window Calls extension: {INSTALL_HINT}")
        self._wc("Unmaximize", window.id)
        self._wc("Resize", window.id, int(width), int(height))

    def move_window(self, window: Window, x: int, y: int) -> None:
        if not self.has_window_calls or self._placeholder(window):
            raise NotSupported(f"moving windows needs the Window Calls extension: {INSTALL_HINT}")
        self._wc("Unmaximize", window.id)
        self._wc("Move", window.id, int(x), int(y))

    def snap(self, window: Window, position: str) -> bool:
        """Use GNOME's own half-tiling shortcuts. Returns False if not applicable."""
        combo = {"left": "super+Left", "right": "super+Right", "maximize": "super+Up", "full": "super+Up"}.get(position)
        if not combo:
            return False
        if not self._placeholder(window):
            self.focus_window(window)
        self._keys(combo)
        return True

    # Workspaces ----------------------------------------------------------
    def _ws_binding(self, kind: str, n: int) -> str:
        try:
            out = run(["gsettings", "get", "org.gnome.desktop.wm.keybindings", f"{kind}-{n}"])
            accels = re.findall(r"'([^']+)'", out)
            if accels:
                return gsettings_accel_to_combo(accels[0])
        except CommandError:
            pass
        if kind == "switch-to-workspace" and n == 1:
            return "super+Home"
        raise NotSupported(
            f"no keyboard shortcut is set for '{kind} {n}' in GNOME Settings > Keyboard > Shortcuts > Navigation"
        )

    def list_workspaces(self) -> list[dict[str, Any]]:
        try:
            n = int(run(["gsettings", "get", "org.gnome.desktop.wm.preferences", "num-workspaces"]).strip())
        except (CommandError, ValueError):
            raise NotSupported("can't read GNOME workspaces")
        return [{"id": i + 1, "name": str(i + 1)} for i in range(n)]

    def switch_workspace(self, workspace: str | int) -> None:
        if not str(workspace).isdigit():
            raise NotSupported("GNOME workspaces are numbered; say a number")
        self._keys(self._ws_binding("switch-to-workspace", int(workspace)))

    # Screen ----------------------------------------------------------------
    def monitors(self) -> list[Monitor]:
        try:
            text = self._gdbus(
                "org.gnome.Mutter.DisplayConfig",
                "/org/gnome/Mutter/DisplayConfig",
                "org.gnome.Mutter.DisplayConfig.GetCurrentState",
            )
            mons = parse_display_config(text)
            if mons:
                return mons
        except CommandError as e:
            log.debug("DisplayConfig failed: %s", e)
        from incanta.desktop.generic import probe_monitors

        return probe_monitors()

    def lock_screen(self) -> None:
        try:
            self._gdbus("org.gnome.ScreenSaver", "/org/gnome/ScreenSaver", "org.gnome.ScreenSaver.Lock")
        except CommandError:
            lock_session()
