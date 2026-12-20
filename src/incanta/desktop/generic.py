"""Shared helpers for desktop adapters, plus the ``generic`` fallback adapter.

The generic adapter is used when no compositor-specific adapter matches. It can
still report monitors (``wlr-randr --json`` or ``xrandr --listmonitors``),
launch apps and lock the screen; window management raises ``NotSupported``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
from collections.abc import Sequence
from typing import Any

from incanta.desktop.base import DesktopAdapter, Monitor, NotSupported, Window

log = logging.getLogger("incanta.desktop")

DEFAULT_TIMEOUT = 3.0


class CommandError(RuntimeError):
    """A helper command failed (non-zero exit, missing binary, timeout)."""


def which(binary: str) -> str | None:
    return shutil.which(binary)


def run(
    cmd: Sequence[str],
    *,
    timeout: float = DEFAULT_TIMEOUT,
    input: str | None = None,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> str:
    """Run a command and return stdout. Raises ``CommandError`` on failure."""
    try:
        proc = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            timeout=timeout,
            input=input,
            env=env,
        )
    except FileNotFoundError as e:
        raise CommandError(f"`{cmd[0]}` is not installed") from e
    except subprocess.TimeoutExpired as e:
        raise CommandError(f"`{' '.join(cmd[:3])}` timed out after {timeout:.0f}s") from e
    if check and proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise CommandError(f"`{' '.join(cmd[:3])}` failed: {err[-1] if err else f'exit {proc.returncode}'}")
    return proc.stdout


def run_json(cmd: Sequence[str], **kw: Any) -> Any:
    out = run(cmd, **kw)
    try:
        return json.loads(out)
    except json.JSONDecodeError as e:
        raise CommandError(f"`{cmd[0]}` returned invalid JSON") from e


def spawn_detached(argv: Sequence[str]) -> None:
    """Start a process fully detached from Incanta (own session, no stdio)."""
    try:
        subprocess.Popen(
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except FileNotFoundError as e:
        raise CommandError(f"`{argv[0]}` not found") from e


def lock_session() -> None:
    """Desktop-agnostic lock: configured command, then loginctl, then xdg-screensaver."""
    from incanta.config import get_config

    custom = get_config().get("desktop.lock_command")
    if custom:
        import shlex

        spawn_detached(shlex.split(custom))
        return
    if which("loginctl"):
        try:
            run(["loginctl", "lock-session"], timeout=3)
            return
        except CommandError as e:
            log.debug("loginctl lock-session failed: %s", e)
    if which("xdg-screensaver"):
        run(["xdg-screensaver", "lock"], timeout=3)
        return
    raise NotSupported("no screen locker found (set desktop.lock_command)")


# ---------------------------------------------------------------------------
# Monitor discovery helpers (also used by x11/kde adapters)
# ---------------------------------------------------------------------------

def parse_wlr_randr(data: Any) -> list[Monitor]:
    mons: list[Monitor] = []
    for out in data or []:
        if not out.get("enabled", True):
            continue
        mode = next((m for m in out.get("modes", []) if m.get("current")), None)
        if not mode:
            continue
        scale = float(out.get("scale") or 1.0)
        w, h = int(mode["width"]), int(mode["height"])
        if str(out.get("transform", "normal")) in {"90", "270", "flipped-90", "flipped-270"}:
            w, h = h, w
        pos = out.get("position") or {}
        mons.append(
            Monitor(
                name=out.get("name", "?"),
                width=round(w / scale),
                height=round(h / scale),
                x=int(pos.get("x", 0)),
                y=int(pos.get("y", 0)),
                scale=scale,
            )
        )
    return mons


_XRANDR_MON = re.compile(r"^\s*\d+:\s+\+?(\*?)(\S+)\s+(\d+)/\d+x(\d+)/\d+([+-]\d+)([+-]\d+)")


def parse_xrandr_listmonitors(text: str) -> list[Monitor]:
    mons: list[Monitor] = []
    for line in text.splitlines():
        m = _XRANDR_MON.match(line)
        if m:
            star, name, w, h, x, y = m.groups()
            mons.append(Monitor(name=name.lstrip("+*"), width=int(w), height=int(h), x=int(x), y=int(y), focused=bool(star)))
    if mons and not any(m.focused for m in mons):
        mons[0].focused = True
    return mons


def probe_monitors() -> list[Monitor]:
    if which("wlr-randr") and os.environ.get("WAYLAND_DISPLAY"):
        try:
            mons = parse_wlr_randr(run_json(["wlr-randr", "--json"]))
            if mons:
                mons[0].focused = True
                return mons
        except CommandError as e:
            log.debug("wlr-randr failed: %s", e)
    if which("xrandr") and os.environ.get("DISPLAY"):
        try:
            mons = parse_xrandr_listmonitors(run(["xrandr", "--listmonitors"]))
            if mons:
                return mons
        except CommandError as e:
            log.debug("xrandr failed: %s", e)
    return []


class GenericAdapter(DesktopAdapter):
    """Fallback: monitors + launch + lock only."""

    name = "generic"

    @classmethod
    def detect(cls) -> bool:
        return True

    def _nope(self, what: str) -> NotSupported:
        return NotSupported(
            f"{what} isn't supported on this desktop yet "
            f"(detected '{os.environ.get('XDG_CURRENT_DESKTOP') or 'unknown'}'); set desktop.adapter if detection is wrong"
        )

    def list_windows(self) -> list[Window]:
        raise self._nope("listing windows")

    def active_window(self) -> Window | None:
        raise self._nope("reading the active window")

    def focus_window(self, window: Window) -> None:
        raise self._nope("focusing windows")

    def switch_workspace(self, workspace: str | int) -> None:
        raise self._nope("switching workspaces")

    def monitors(self) -> list[Monitor]:
        return probe_monitors()

    def lock_screen(self) -> None:
        lock_session()
