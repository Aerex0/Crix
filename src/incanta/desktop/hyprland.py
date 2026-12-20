"""Hyprland adapter.

Talks to Hyprland over its request socket
(``$XDG_RUNTIME_DIR/hypr/$HYPRLAND_INSTANCE_SIGNATURE/.socket.sock``): one
round-trip is ~0.3 ms, versus ~5 ms for spawning ``hyprctl``. Falls back to
``hyprctl`` when the socket isn't reachable.

Hyprland >= 0.55 configures itself in Lua and its dispatchers take Lua
expressions (``dispatch hl.dsp.focus({window = "address:0x..."})``); older
versions take the classic ``dispatch focuswindow address:0x...`` syntax. The
dialect is auto-detected (``repl return 1`` answers ``1`` only on Lua builds)
and can be forced with ``desktop.hyprland.dispatch = "lua" | "legacy"``.
"""

from __future__ import annotations

import json
import logging
import os
import socket
from pathlib import Path
from typing import Any

from incanta.desktop.base import DesktopAdapter, Monitor, Window
from incanta.desktop.generic import CommandError, lock_session, run, spawn_detached, which

log = logging.getLogger("incanta.desktop.hyprland")


def lua_str(value: Any) -> str:
    """Quote a Python value as a Lua string literal."""
    s = str(value)
    s = s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")
    return f'"{s}"'


def _ws_value(ws: Any) -> Any:
    if isinstance(ws, dict):
        name = ws.get("name")
        wid = ws.get("id")
        if name and not str(name).lstrip("-").isdigit():
            return name
        return wid if wid is not None else name
    return ws


def parse_client(c: dict[str, Any], active_address: str | None = None) -> Window:
    at = c.get("at") or [0, 0]
    size = c.get("size") or [0, 0]
    ws = _ws_value(c.get("workspace") or {})
    fs = c.get("fullscreen", 0)
    return Window(
        id=str(c.get("address", "")),
        title=c.get("title") or "",
        app_id=(c.get("class") or c.get("initialClass") or "").lower(),
        workspace=ws,
        pid=c.get("pid") if isinstance(c.get("pid"), int) and c.get("pid") > 0 else None,
        focused=(active_address is not None and c.get("address") == active_address)
        or (active_address is None and c.get("focusHistoryID") == 0),
        x=int(at[0]),
        y=int(at[1]),
        width=int(size[0]),
        height=int(size[1]),
        floating=bool(c.get("floating")),
        fullscreen=bool(fs) if not isinstance(fs, bool) else fs,
        extra={
            "monitor": c.get("monitor"),
            "xwayland": c.get("xwayland"),
            "initial_class": c.get("initialClass"),
            "pinned": c.get("pinned"),
            "hidden": c.get("hidden"),
            "focus_history": c.get("focusHistoryID"),
        },
    )


def parse_monitor(m: dict[str, Any]) -> Monitor:
    scale = float(m.get("scale") or 1.0)
    w, h = int(m.get("width", 0)), int(m.get("height", 0))
    if int(m.get("transform", 0)) % 2 == 1:  # 90/270 (and flipped variants)
        w, h = h, w
    return Monitor(
        name=m.get("name", "?"),
        width=round(w / scale),
        height=round(h / scale),
        x=int(m.get("x", 0)),
        y=int(m.get("y", 0)),
        scale=scale,
        focused=bool(m.get("focused")),
    )


class HyprlandAdapter(DesktopAdapter):
    name = "hyprland"

    def __init__(self, signature: str | None = None, dialect: str | None = None) -> None:
        self.signature = signature or os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
        runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        self.socket_path = Path(runtime) / "hypr" / self.signature / ".socket.sock"
        if not self.socket_path.exists():
            legacy = Path("/tmp/hypr") / self.signature / ".socket.sock"
            if legacy.exists():
                self.socket_path = legacy
        if dialect is None:
            try:
                from incanta.config import get_config

                dialect = str(get_config().get("desktop.hyprland.dispatch", "auto"))
            except Exception:  # noqa: BLE001
                dialect = "auto"
        self._dialect = None if dialect in (None, "auto") else dialect

    @classmethod
    def detect(cls) -> bool:
        return bool(os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"))

    # IPC ---------------------------------------------------------------
    def request(self, msg: str, timeout: float = 2.0) -> str:
        """Send one request to Hyprland and return the raw reply."""
        if self.socket_path.exists():
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(timeout)
                    s.connect(str(self.socket_path))
                    s.sendall(msg.encode())
                    chunks = []
                    while True:
                        chunk = s.recv(65536)
                        if not chunk:
                            break
                        chunks.append(chunk)
                return b"".join(chunks).decode("utf-8", "replace")
            except OSError as e:
                log.debug("hyprland socket failed (%s), falling back to hyprctl", e)
        return self._hyprctl(msg)

    def _hyprctl(self, msg: str) -> str:
        head, _, arg = msg.partition(" ")
        flags, _, cmd = head.rpartition("/")
        argv = ["hyprctl"] + (["-j"] if "j" in flags else []) + [cmd] + ([arg] if arg else [])
        return run(argv, check=False)

    def query(self, what: str) -> Any:
        raw = self.request(f"j/{what}").strip()
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError as e:
            raise CommandError(f"hyprland returned non-JSON for {what}: {raw[:80]}") from e

    @property
    def dialect(self) -> str:
        if self._dialect is None:
            try:
                self._dialect = "lua" if self.request("repl return 1").strip() == "1" else "legacy"
            except Exception:  # noqa: BLE001
                self._dialect = "legacy"
        return self._dialect

    def dispatch(self, legacy: str, lua: str) -> None:
        """Run a dispatcher, choosing the syntax for this Hyprland version."""
        expr = lua if self.dialect == "lua" else legacy
        reply = self.request(f"/dispatch {expr}").strip()
        if reply.lower() not in {"ok", ""}:
            raise CommandError(f"hyprland: {reply.splitlines()[0][:200]}")

    @staticmethod
    def _sel(window: Window) -> str:
        return f"address:{window.id}"

    # Windows -------------------------------------------------------------
    def list_windows(self) -> list[Window]:
        clients = self.query("clients") or []
        active = self.query("activewindow") or {}
        addr = active.get("address") if isinstance(active, dict) else None
        wins = [
            parse_client(c, addr or "")
            for c in clients
            if c.get("mapped", True) and not c.get("hidden", False) and (c.get("class") or c.get("title"))
        ]
        # Most recently focused first: what users usually mean by "that window".
        wins.sort(key=lambda w: (w.extra.get("focus_history") if isinstance(w.extra.get("focus_history"), int) else 999))
        return wins

    def active_window(self) -> Window | None:
        c = self.query("activewindow")
        if not isinstance(c, dict) or not c.get("address"):
            return None
        return parse_client(c, c.get("address"))

    def focus_window(self, window: Window) -> None:
        sel = self._sel(window)
        self.dispatch(f"focuswindow {sel}", f"hl.dsp.focus({{ window = {lua_str(sel)} }})")

    def close_window(self, window: Window) -> None:
        sel = self._sel(window)
        self.dispatch(f"closewindow {sel}", f"hl.dsp.window.close({{ window = {lua_str(sel)} }})")

    def move_window_to_workspace(self, window: Window, workspace: str | int) -> None:
        sel = self._sel(window)
        self.dispatch(
            f"movetoworkspacesilent {workspace},{sel}",
            f"hl.dsp.window.move({{ workspace = {lua_str(workspace)}, follow = false, window = {lua_str(sel)} }})",
        )

    def set_fullscreen(self, window: Window, on: bool = True) -> None:
        sel = self._sel(window)
        if self.dialect == "lua":
            action = "set" if on else "unset"
            self.dispatch("", f"hl.dsp.window.fullscreen({{ mode = \"fullscreen\", action = {lua_str(action)}, window = {lua_str(sel)} }})")
            return
        if bool(window.fullscreen) == on:
            return
        # Legacy `fullscreen` acts on the focused window.
        self.focus_window(window)
        self.dispatch("fullscreen 0", "")

    def set_floating(self, window: Window, on: bool = True) -> None:
        sel = self._sel(window)
        self.dispatch(
            f"{'setfloating' if on else 'settiled'} {sel}",
            f"hl.dsp.window.float({{ action = {lua_str('on' if on else 'off')}, window = {lua_str(sel)} }})",
        )

    def resize_window(self, window: Window, width: int, height: int) -> None:
        sel = self._sel(window)
        self.dispatch(
            f"resizewindowpixel exact {int(width)} {int(height)},{sel}",
            f"hl.dsp.window.resize({{ x = {int(width)}, y = {int(height)}, relative = false, window = {lua_str(sel)} }})",
        )

    def move_window(self, window: Window, x: int, y: int) -> None:
        sel = self._sel(window)
        self.dispatch(
            f"movewindowpixel exact {int(x)} {int(y)},{sel}",
            f"hl.dsp.window.move({{ x = {int(x)}, y = {int(y)}, relative = false, window = {lua_str(sel)} }})",
        )

    # Workspaces ----------------------------------------------------------
    def list_workspaces(self) -> list[dict[str, Any]]:
        wss = self.query("workspaces") or []
        cur = self.current_workspace()
        out = []
        for w in wss:
            ident = _ws_value(w)
            out.append(
                {
                    "id": ident,
                    "name": w.get("name"),
                    "monitor": w.get("monitor"),
                    "windows": w.get("windows", 0),
                    "focused": ident == cur,
                    "special": str(w.get("name", "")).startswith("special"),
                    "last_window": w.get("lastwindowtitle"),
                }
            )
        out.sort(key=lambda w: (w["special"], w["id"] if isinstance(w["id"], int) else 10_000))
        return out

    def current_workspace(self) -> str | int | None:
        ws = self.query("activeworkspace")
        return _ws_value(ws) if isinstance(ws, dict) else None

    def switch_workspace(self, workspace: str | int) -> None:
        self.dispatch(f"workspace {workspace}", f"hl.dsp.focus({{ workspace = {lua_str(workspace)} }})")

    # Screen ----------------------------------------------------------------
    def monitors(self) -> list[Monitor]:
        return [parse_monitor(m) for m in (self.query("monitors") or []) if not m.get("disabled")]

    def work_area(self, monitor: Monitor) -> tuple[int, int, int, int]:
        """Usable area of ``monitor`` (minus bars/gaps reserved by layer shells)."""
        for m in self.query("monitors") or []:
            if m.get("name") == monitor.name:
                r = m.get("reserved") or [0, 0, 0, 0]
                left, top, right, bottom = (int(v) for v in (list(r) + [0, 0, 0, 0])[:4])
                return (monitor.x + left, monitor.y + top, monitor.width - left - right, monitor.height - top - bottom)
        return (monitor.x, monitor.y, monitor.width, monitor.height)

    def cursor_position(self) -> tuple[int, int]:
        pos = self.query("cursorpos") or {}
        return int(pos.get("x", 0)), int(pos.get("y", 0))

    def move_cursor(self, x: int, y: int) -> None:
        """Warp the pointer exactly (logical global coords). Used by input backends."""
        self.dispatch(f"movecursor {int(x)} {int(y)}", f"hl.dsp.cursor.move({{ x = {int(x)}, y = {int(y)} }})")

    # Session -----------------------------------------------------------------
    def lock_screen(self) -> None:
        from incanta.config import get_config

        if not get_config().get("desktop.lock_command") and which("hyprlock"):
            spawn_detached(["hyprlock"])
            return
        lock_session()

    def launch(self, command: str) -> None:
        """Launch via Hyprland so the app inherits the compositor's environment."""
        try:
            self.dispatch(f"exec {command}", f"hl.dsp.exec_cmd({lua_str(command)})")
        except CommandError as e:
            log.debug("hyprland exec failed (%s); spawning directly", e)
            super().launch(command)

    def __repr__(self) -> str:
        return f"<HyprlandAdapter dialect={self._dialect or 'auto'}>"
