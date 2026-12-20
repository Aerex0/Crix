"""KDE Plasma (KWin) adapter.

Strategy, in order:
  1. ``kdotool`` (xdotool-alike for KWin) when installed: fast, full control.
  2. KWin scripting over D-Bus: load a temporary JS file with
     ``org.kde.kwin.Scripting.loadScript``, run it, read the lines it ``print()``s
     from the user journal (tagged with a unique marker), then unload it.
Monitors come from ``kscreen-doctor -j`` (falls back to xrandr/wlr-randr).
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from incanta.desktop.base import DesktopAdapter, Monitor, NotSupported, Window
from incanta.desktop.generic import CommandError, lock_session, probe_monitors, run, which

log = logging.getLogger("incanta.desktop.kde")

# Works on Plasma 6 (windowList/activeWindow) and Plasma 5 (clientList/activeClient).
_LIST_JS = r"""
var W = workspace.windowList ? workspace.windowList() : workspace.clientList();
var A = workspace.activeWindow !== undefined ? workspace.activeWindow : workspace.activeClient;
var out = [];
for (var i = 0; i < W.length; i++) {
  var w = W[i];
  if (!w.normalWindow && !w.dialog) continue;
  var g = w.frameGeometry || w.geometry;
  var d = w.desktops ? (w.desktops.length ? w.desktops[0].x11DesktopNumber : -1) : w.desktop;
  out.push({id: String(w.internalId), title: w.caption, app: String(w.resourceClass), pid: w.pid,
            focused: w === A, x: g.x, y: g.y, width: g.width, height: g.height,
            fullscreen: w.fullScreen, desktop: d, minimized: w.minimized});
}
print("%MARK%" + JSON.stringify(out));
"""

_FIND_JS = r"""
var W = workspace.windowList ? workspace.windowList() : workspace.clientList();
var T = null;
for (var i = 0; i < W.length; i++) if (String(W[i].internalId) === "%ID%") T = W[i];
if (T) { %BODY% }
print("%MARK%" + (T ? "ok" : "missing"));
"""


def parse_kwin_list(items: list[dict[str, Any]]) -> list[Window]:
    return [
        Window(
            id=str(d.get("id")),
            title=d.get("title") or "",
            app_id=(d.get("app") or "").lower(),
            workspace=d.get("desktop") if isinstance(d.get("desktop"), int) and d.get("desktop") > 0 else None,
            pid=d.get("pid") or None,
            focused=bool(d.get("focused")),
            x=int(d.get("x") or 0),
            y=int(d.get("y") or 0),
            width=int(d.get("width") or 0),
            height=int(d.get("height") or 0),
            fullscreen=bool(d.get("fullscreen")),
            extra={"minimized": d.get("minimized")},
        )
        for d in items
    ]


def parse_kscreen(data: dict[str, Any]) -> list[Monitor]:
    mons = []
    for o in data.get("outputs", []):
        if not (o.get("enabled") and o.get("connected", True)):
            continue
        mode = next((m for m in o.get("modes", []) if str(m.get("id")) == str(o.get("currentModeId"))), None)
        size = (mode or {}).get("size") or o.get("size") or {}
        w, h = int(size.get("width", 0)), int(size.get("height", 0))
        if int(o.get("rotation", 1)) in (2, 8):
            w, h = h, w
        scale = float(o.get("scale") or 1.0)
        pos = o.get("pos") or {}
        mons.append(
            Monitor(
                name=o.get("name", "?"),
                width=round(w / scale),
                height=round(h / scale),
                x=int(pos.get("x", 0)),
                y=int(pos.get("y", 0)),
                scale=scale,
                focused=bool(o.get("priority") == 1 or o.get("primary")),
            )
        )
    return mons


class KdeAdapter(DesktopAdapter):
    name = "kde"

    @classmethod
    def detect(cls) -> bool:
        return bool(os.environ.get("KDE_FULL_SESSION")) or "kde" in os.environ.get("XDG_CURRENT_DESKTOP", "").lower()

    @property
    def kdotool(self) -> bool:
        return bool(which("kdotool"))

    # KWin scripting --------------------------------------------------------
    def _dbus(self, path: str, method: str, *args: str) -> str:
        return run(["gdbus", "call", "--session", "--dest", "org.kde.KWin", "--object-path", path, "--method", method, *args])

    def run_script(self, js: str, timeout: float = 2.0) -> str | None:
        """Run a KWin script and return what it printed after the marker."""
        mark = f"INCANTA-{uuid.uuid4().hex[:10]}:"
        name = mark.rstrip(":")
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as fh:
            fh.write(js.replace("%MARK%", mark))
            path = fh.name
        since = f"@{time.time() - 1:.0f}"
        try:
            out = self._dbus("/Scripting", "org.kde.kwin.Scripting.loadScript", path, name)
            m = re.search(r"(-?\d+)", out)
            sid = m.group(1) if m else "0"
            for obj in (f"/Scripting/Script{sid}", f"/{sid}"):
                try:
                    self._dbus(obj, "org.kde.kwin.Script.run")
                    break
                except CommandError:
                    continue
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                log_text = run(["journalctl", "--user", "--since", since, "-o", "cat", "--no-pager", "-g", mark], check=False)
                for line in log_text.splitlines():
                    if mark in line:
                        return line.split(mark, 1)[1]
                time.sleep(0.1)
            return None
        finally:
            try:
                self._dbus("/Scripting", "org.kde.kwin.Scripting.unloadScript", name)
            except CommandError:
                pass
            Path(path).unlink(missing_ok=True)

    def _on_window(self, window: Window, body: str) -> None:
        res = self.run_script(_FIND_JS.replace("%ID%", window.id.replace('"', "")).replace("%BODY%", body))
        if res == "missing":
            raise CommandError(f"window {window.label()} is gone")

    # Windows ------------------------------------------------------------------
    def list_windows(self) -> list[Window]:
        res = self.run_script(_LIST_JS)
        if res is not None:
            return parse_kwin_list(json.loads(res))
        if self.kdotool:
            return self._kdotool_list()
        raise NotSupported("couldn't query KWin (install kdotool for reliable window control on Plasma)")

    def _kdotool_list(self) -> list[Window]:
        ids = run(["kdotool", "search", "--class", "."]).split()
        try:
            active = run(["kdotool", "getactivewindow"]).strip()
        except CommandError:
            active = ""
        wins = []
        for wid in ids:
            title = run(["kdotool", "getwindowname", wid], check=False).strip()
            cls = run(["kdotool", "getwindowclassname", wid], check=False).strip()
            wins.append(Window(id=wid, title=title, app_id=cls.lower(), focused=wid == active, extra={"kdotool": True}))
        return wins

    def active_window(self) -> Window | None:
        return next((w for w in self.list_windows() if w.focused), None)

    def focus_window(self, window: Window) -> None:
        if window.extra.get("kdotool"):
            run(["kdotool", "windowactivate", window.id])
            return
        self._on_window(window, "if (workspace.activeWindow !== undefined) workspace.activeWindow = T; else workspace.activeClient = T;")

    def close_window(self, window: Window) -> None:
        if window.extra.get("kdotool"):
            run(["kdotool", "windowclose", window.id])
            return
        self._on_window(window, "T.closeWindow();")

    def move_window_to_workspace(self, window: Window, workspace: str | int) -> None:
        n = int(workspace)
        self._on_window(
            window,
            f"if (workspace.desktops) T.desktops = [workspace.desktops[{n - 1}]]; else T.desktop = {n};",
        )

    def set_fullscreen(self, window: Window, on: bool = True) -> None:
        self._on_window(window, f"T.fullScreen = {'true' if on else 'false'};")

    def resize_window(self, window: Window, width: int, height: int) -> None:
        self._on_window(
            window,
            f"var g = T.frameGeometry; T.setMaximize && T.setMaximize(false, false); "
            f"T.frameGeometry = {{x: g.x, y: g.y, width: {int(width)}, height: {int(height)}}};",
        )

    def move_window(self, window: Window, x: int, y: int) -> None:
        self._on_window(
            window,
            f"var g = T.frameGeometry; T.setMaximize && T.setMaximize(false, false); "
            f"T.frameGeometry = {{x: {int(x)}, y: {int(y)}, width: g.width, height: g.height}};",
        )

    # Workspaces -----------------------------------------------------------------
    def switch_workspace(self, workspace: str | int) -> None:
        n = int(workspace)
        res = self.run_script(
            f"if (workspace.desktops) workspace.currentDesktop = workspace.desktops[{n - 1}]; "
            f"else workspace.currentDesktop = {n}; print('%MARK%ok');"
        )
        if res is None:
            raise CommandError("KWin didn't answer")

    # Screen -----------------------------------------------------------------------
    def monitors(self) -> list[Monitor]:
        if which("kscreen-doctor"):
            try:
                mons = parse_kscreen(json.loads(run(["kscreen-doctor", "-j"])))
                if mons:
                    if not any(m.focused for m in mons):
                        mons[0].focused = True
                    return mons
            except (CommandError, json.JSONDecodeError) as e:
                log.debug("kscreen-doctor failed: %s", e)
        return probe_monitors()

    def lock_screen(self) -> None:
        try:
            run(["gdbus", "call", "--session", "--dest", "org.freedesktop.ScreenSaver", "--object-path",
                 "/ScreenSaver", "--method", "org.freedesktop.ScreenSaver.Lock"])
        except CommandError:
            lock_session()
