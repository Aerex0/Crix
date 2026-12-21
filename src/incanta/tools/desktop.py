"""Window, workspace, monitor and app tools (thin layer over ``incanta.desktop``)."""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import time
from dataclasses import asdict
from pathlib import Path
from typing import Literal

from incanta.core.tools import Risk, ToolResult, tool
from incanta.desktop import (
    DesktopEntry,
    Monitor,
    NotSupported,
    Window,
    find_apps,
    get_desktop,
    list_desktop_entries,
    terminal_command,
)
from incanta.system import files as F

_ACTIVE_WORDS = {"", "this", "current", "active", "it", "this window", "current window", "active window", "focused"}

Position = Literal[
    "left", "right", "top", "bottom",
    "top-left", "top-right", "bottom-left", "bottom-right",
    "left-third", "center-third", "right-third", "left-two-thirds", "right-two-thirds",
    "center", "maximize",
]


def _cfg(key: str, default):
    try:
        from incanta.config import get_config

        return get_config().get(key, default)
    except Exception:  # noqa: BLE001
        return default


def _t(fn, *a, **k):
    return asyncio.to_thread(fn, *a, **k)


def resolve_window(query: str | None) -> Window:
    """Find a window by fuzzy app/title query; None or 'this' means the active window."""
    d = get_desktop()
    if query is None or query.strip().lower() in _ACTIVE_WORDS:
        w = d.active_window()
        if w is None:
            raise LookupError("No window is focused.")
        return w
    matches = d.find_windows(query)
    if not matches:
        names = ", ".join(sorted({w.app_id for w in d.list_windows()})) or "none"
        raise LookupError(f"No window matches '{query}'. Open apps: {names}.")
    return matches[0]


def _name(w: Window) -> str:
    if w.extra.get("placeholder"):
        return "the active window"
    title = w.title if len(w.title) <= 60 else w.title[:57] + "..."
    return f"{w.app_id} ({title})" if title else w.app_id


def _wins_data(wins: list[Window]) -> list[dict]:
    return [{k: v for k, v in asdict(w).items() if k != "extra"} for w in wins]


# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------

@tool(risk=Risk.SAFE, category="desktop")
async def list_windows() -> ToolResult:
    """List open windows with their app, title and workspace (focused one marked with *)."""
    wins = await _t(get_desktop().list_windows)
    if not wins:
        return ToolResult(output="No windows are open.", data=[])
    lines = [f"{'*' if w.focused else '-'} [ws {w.workspace}] {w.app_id}: {w.title[:80]}" for w in wins]
    return ToolResult(output=f"{len(wins)} windows:\n" + "\n".join(lines), data=_wins_data(wins))


@tool(risk=Risk.SAFE, category="desktop")
async def active_window() -> ToolResult:
    """Get the focused window: app, title, workspace and geometry."""
    w = await _t(get_desktop().active_window)
    if w is None:
        return ToolResult(output="No window is focused.")
    if w.extra.get("placeholder"):
        return ToolResult(output="This desktop doesn't expose window details (install the Window Calls extension on GNOME).")
    return ToolResult(
        output=f"{w.app_id}: {w.title} (workspace {w.workspace}, {w.width}x{w.height} at {w.x},{w.y})",
        data=_wins_data([w])[0],
    )


@tool(risk=Risk.LOW, category="desktop")
async def focus_window(query: str) -> str:
    """Bring a window to the front by app name or title words (switches workspace if needed).

    Args:
        query: App or title, e.g. "firefox", "spotify", "inbox".
    """
    w = await _t(resolve_window, query)
    await _t(get_desktop().focus_window, w)
    return f"Focused {_name(w)}."


@tool(risk=Risk.LOW, category="desktop")
async def close_window(query: str | None = None) -> str:
    """Close a window (asks the app to close, so unsaved-work prompts still appear).

    Args:
        query: App or title to close; omit for the focused window.
    """
    w = await _t(resolve_window, query)
    await _t(get_desktop().close_window, w)
    return f"Closed {_name(w)}."


@tool(risk=Risk.LOW, category="desktop")
async def toggle_fullscreen(query: str | None = None) -> str:
    """Toggle fullscreen for a window.

    Args:
        query: App or title; omit for the focused window.
    """
    w = await _t(resolve_window, query)
    on = not w.fullscreen
    await _t(get_desktop().set_fullscreen, w, on)
    return f"{'Fullscreened' if on else 'Left fullscreen for'} {_name(w)}."


@tool(risk=Risk.LOW, category="desktop")
async def toggle_floating(query: str | None = None) -> str:
    """Toggle a window between floating and tiled (tiling window managers).

    Args:
        query: App or title; omit for the focused window.
    """
    w = await _t(resolve_window, query)
    on = not w.floating
    await _t(get_desktop().set_floating, w, on)
    return f"{_name(w)} is now {'floating' if on else 'tiled'}."


# ---------------------------------------------------------------------------
# Arranging
# ---------------------------------------------------------------------------

def compute_geometry(position: str, area: tuple[int, int, int, int], gap: int = 0) -> tuple[int, int, int, int]:
    """Target (x, y, w, h) for ``position`` inside work area ``area``."""
    ax, ay, aw, ah = area
    p = position.lower().replace("_", "-").replace(" ", "-")
    p = {"full": "maximize", "maximise": "maximize", "max": "maximize", "left-half": "left", "right-half": "right",
         "top-half": "top", "bottom-half": "bottom", "middle": "center", "centre": "center"}.get(p, p)
    fx = {"left": (0, .5), "right": (.5, .5), "top-left": (0, .5), "top-right": (.5, .5), "bottom-left": (0, .5),
          "bottom-right": (.5, .5), "top": (0, 1), "bottom": (0, 1), "maximize": (0, 1), "center": (.15, .7),
          "left-third": (0, 1 / 3), "center-third": (1 / 3, 1 / 3), "right-third": (2 / 3, 1 / 3),
          "left-two-thirds": (0, 2 / 3), "right-two-thirds": (1 / 3, 2 / 3)}
    fy = {"top": (0, .5), "bottom": (.5, .5), "top-left": (0, .5), "top-right": (0, .5), "bottom-left": (.5, .5),
          "bottom-right": (.5, .5), "center": (.1, .8)}
    if p not in fx:
        raise ValueError(f"Unknown position '{position}'. Use left, right, top, bottom, top-left, ..., left-third, center, maximize.")
    x0, xw = fx[p]
    y0, yh = fy.get(p, (0, 1))
    x, y = ax + round(aw * x0), ay + round(ah * y0)
    w, h = round(aw * xw), round(ah * yh)
    return x + gap, y + gap, max(100, w - 2 * gap), max(100, h - 2 * gap)


def _monitor_for(w: Window, mons: list[Monitor]) -> Monitor:
    cx, cy = w.x + w.width // 2, w.y + w.height // 2
    for m in mons:
        if m.x <= cx < m.x + m.width and m.y <= cy < m.y + m.height:
            return m
    return next((m for m in mons if m.focused), mons[0])


def _place(w: Window, position: str, monitor: str | None = None) -> str:
    d = get_desktop()
    mons = d.monitors()
    if not mons:
        raise NotSupported("couldn't read the monitor layout")
    mon = next((m for m in mons if monitor and monitor.lower() in m.name.lower()), None) or _monitor_for(w, mons)
    area = d.work_area(mon) if hasattr(d, "work_area") else (mon.x, mon.y, mon.width, mon.height)
    gap = int(_cfg("desktop.arrange_gap", 4))
    x, y, width, height = compute_geometry(position, area, gap)
    try:
        if w.fullscreen:
            d.set_fullscreen(w, False)
        if not w.floating and d.name in {"hyprland", "sway"}:
            d.set_floating(w, True)
        d.move_window(w, x, y)
        d.resize_window(w, width, height)
        d.move_window(w, x, y)  # some WMs clamp the first move to the old size
    except NotSupported:
        snap = getattr(d, "snap", None)
        if snap and snap(w, position.lower()):
            return f"Snapped {_name(w)} to the {position}."
        raise
    return f"Put {_name(w)} on the {position.replace('-', ' ')} of {mon.name}."


@tool(risk=Risk.LOW, category="desktop")
async def arrange_window(position: Position, query: str | None = None, monitor: str | None = None) -> str:
    """Place a window on part of the screen, e.g. "put firefox on the left half".

    Args:
        position: Where: left/right/top/bottom halves, quarters like top-left, thirds, center, or maximize.
        query: App or title; omit for the focused window.
        monitor: Monitor name to move it to (default: the one it's on).
    """
    w = await _t(resolve_window, query)
    return await _t(_place, w, position, monitor)


@tool(risk=Risk.LOW, category="desktop")
async def split_screen(left: str, right: str) -> str:
    """Show two apps side by side: one on the left half, one on the right half.

    Args:
        left: App or title for the left half.
        right: App or title for the right half.
    """
    d = get_desktop()
    wl = await _t(resolve_window, left)
    wr = await _t(resolve_window, right)
    if wl.id == wr.id:
        raise LookupError(f"'{left}' and '{right}' are the same window.")
    cur = await _t(d.current_workspace)
    if cur is not None:
        for w in (wl, wr):
            if w.workspace != cur:
                await _t(d.move_window_to_workspace, w, cur)
    await _t(_place, wl, "left")
    await _t(_place, wr, "right")
    await _t(d.focus_window, wl)
    return f"{_name(wl)} is on the left, {_name(wr)} on the right."


# ---------------------------------------------------------------------------
# Workspaces & monitors
# ---------------------------------------------------------------------------

def _ws(workspace: str) -> str | int:
    s = str(workspace).strip()
    return int(s) if s.lstrip("-").isdigit() else s


@tool(risk=Risk.LOW, category="desktop")
async def switch_workspace(workspace: str) -> str:
    """Switch to a workspace / virtual desktop.

    Args:
        workspace: Number like "3", a name, or relative "+1" / "-1" where supported.
    """
    await _t(get_desktop().switch_workspace, _ws(workspace))
    return f"Switched to workspace {workspace}."


@tool(risk=Risk.LOW, category="desktop")
async def move_window_to_workspace(workspace: str, query: str | None = None, follow: bool = False) -> str:
    """Move a window to another workspace.

    Args:
        workspace: Target workspace number or name.
        query: App or title; omit for the focused window.
        follow: Also switch to that workspace.
    """
    d = get_desktop()
    w = await _t(resolve_window, query)
    await _t(d.move_window_to_workspace, w, _ws(workspace))
    if follow:
        await _t(d.switch_workspace, _ws(workspace))
        await _t(d.focus_window, w)
    return f"Moved {_name(w)} to workspace {workspace}."


@tool(risk=Risk.SAFE, category="desktop")
async def list_workspaces() -> ToolResult:
    """List workspaces with their window counts (current one marked with *)."""
    wss = await _t(get_desktop().list_workspaces)
    lines = [f"{'*' if w.get('focused') else '-'} {w.get('id')}: {w.get('windows', '?')} windows" for w in wss]
    return ToolResult(output="\n".join(lines) or "No workspaces.", data=wss)


@tool(risk=Risk.SAFE, category="desktop")
async def list_monitors() -> ToolResult:
    """List monitors with logical resolution, position and scale."""
    mons = await _t(get_desktop().monitors)
    if not mons:
        return ToolResult(output="Couldn't detect any monitors.", data=[])
    lines = [f"{'*' if m.focused else '-'} {m.name}: {m.width}x{m.height} at {m.x},{m.y}, scale {m.scale:g}" for m in mons]
    return ToolResult(output="\n".join(lines), data=[asdict(m) for m in mons])


@tool(risk=Risk.LOW, category="desktop")
async def lock_screen() -> str:
    """Lock the screen."""
    await _t(get_desktop().lock_screen)
    return "Locking the screen."


# ---------------------------------------------------------------------------
# Apps
# ---------------------------------------------------------------------------

def window_matches_app(w: Window, e: DesktopEntry) -> bool:
    app = w.app_id.lower()
    if not app:
        return False
    cands = {c for c in (e.wm_class.lower(), e.binary(), e.id.lower(), e.id.lower().split(".")[-1], e.name.lower()) if c}
    return app in cands or any(len(c) >= 4 and (c in app or app in c) for c in cands)


def _launch_and_wait(argv: list[str], label: str, entry: DesktopEntry | None, timeout: float) -> str:
    d = get_desktop()
    try:
        before = {w.id for w in d.list_windows()}
    except NotSupported:
        before = None
    d.launch(shlex.join(argv))
    if before is None:
        return f"Opening {label}."
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(0.25)
        try:
            new = [w for w in d.list_windows() if w.id not in before]
        except NotSupported:
            return f"Opening {label}."
        if new:
            match = next((w for w in new if entry and window_matches_app(w, entry)), new[0])
            try:
                d.focus_window(match)
            except Exception:  # noqa: BLE001
                pass
            return f"Opened {label}."
    return f"Started {label}; no window appeared yet (it may still be loading)."


_EXACT_APP_SCORE = 190.0  # an exact name, id or binary match


def folder_named(name: str, home: Path | None = None) -> Path | None:
    """The folder a spoken name means: a path, or a folder directly in home ("documents")."""
    text = name.strip()
    if not text:
        return None
    path = Path(os.path.expanduser(text))
    if path.is_absolute():
        return path if path.is_dir() else None
    home = home or Path.home()
    wanted = text.lower().removesuffix(" folder").strip()
    try:
        return next((c for c in home.iterdir() if c.is_dir() and c.name.lower() == wanted), None)
    except OSError:
        return None


def _open_app(name: str, new_window: bool) -> str:
    timeout = float(_cfg("desktop.launch_wait", 5.0))
    matches = find_apps(name)
    # "open documents" means the folder, unless an app has exactly that name.
    if not matches or matches[0][0] < _EXACT_APP_SCORE:
        folder = folder_named(name)
        if folder is not None:
            F.open_path(folder)
            return f"Opened the {folder.name} folder."
    if not matches:
        exe = shutil.which(name.strip().split()[0]) if name.strip() else None
        if exe:
            argv = [os.path.expanduser(a) for a in shlex.split(name)]
            return _launch_and_wait(argv, name, None, timeout)
        raise LookupError(f"No installed app matches '{name}'. Try list_apps to see what's installed.")
    entry = matches[0][1]
    d = get_desktop()
    if not new_window:
        try:
            existing = [w for w in d.list_windows() if window_matches_app(w, entry)]
        except NotSupported:
            existing = []
        if existing:
            d.focus_window(existing[0])
            return f"{entry.name} was already open; switched to it."
    argv = entry.command()
    if not argv:
        if shutil.which("gtk-launch"):
            argv = ["gtk-launch", entry.id]
        else:
            raise LookupError(f"{entry.name} has no command to run.")
    if entry.terminal:
        argv = terminal_command() + argv
    return _launch_and_wait(argv, entry.name, entry, timeout)


@tool(risk=Risk.LOW, category="desktop")
async def open_app(name: str, new_window: bool = False) -> str:
    """Open an installed application by name, or switch to it if it is already open.

    Args:
        name: App name or description, e.g. "firefox", "files", "terminal", "spotify".
        new_window: Launch a new instance even if one is already open.
    """
    return await _t(_open_app, name, new_window)


@tool(risk=Risk.SAFE, category="desktop")
async def list_apps(query: str | None = None) -> ToolResult:
    """List installed applications, optionally filtered by a search phrase.

    Args:
        query: Filter like "browser", "music", "editor"; omit for all apps.
    """
    if query:
        hits = [e for _, e in await _t(find_apps, query, None, 15)]
    else:
        hits = await _t(list_desktop_entries)
    if not hits:
        return ToolResult(output=f"No apps match '{query}'.", data=[])
    names = [e.name for e in hits]
    shown = ", ".join(names[:80]) + (f" (+{len(names) - 80} more)" if len(names) > 80 else "")
    return ToolResult(output=f"{len(names)} apps: {shown}", data=[{"id": e.id, "name": e.name, "exec": e.exec} for e in hits])
