"""Desktop adapter interface.

One adapter per compositor/desktop: Hyprland, GNOME, KDE Plasma, Sway, X11.
``incanta.desktop.get_desktop()`` picks the right one at runtime.

Every method is synchronous and fast (shell out to hyprctl/swaymsg/gdbus/qdbus
etc.). Methods that a desktop can't do raise ``NotSupported`` with a short
human reason; callers turn that into a spoken message.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


class NotSupported(Exception):
    pass


@dataclass
class Window:
    id: str                    # adapter-specific handle (address, con_id, uuid, xid)
    title: str
    app_id: str                # wm_class / app_id, lowercase where possible
    workspace: str | int | None = None
    pid: int | None = None
    focused: bool = False
    x: int = 0
    y: int = 0
    width: int = 0
    height: int = 0
    floating: bool = False
    fullscreen: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    def label(self) -> str:
        return f"{self.app_id}: {self.title}" if self.title else self.app_id


@dataclass
class Monitor:
    name: str
    width: int
    height: int
    x: int = 0
    y: int = 0
    scale: float = 1.0
    focused: bool = False


class DesktopAdapter(ABC):
    name: str = "generic"

    @classmethod
    @abstractmethod
    def detect(cls) -> bool:
        """Return True if this adapter matches the running session."""

    # Windows ------------------------------------------------------------
    @abstractmethod
    def list_windows(self) -> list[Window]: ...

    @abstractmethod
    def active_window(self) -> Window | None: ...

    @abstractmethod
    def focus_window(self, window: Window) -> None: ...

    def close_window(self, window: Window) -> None:
        raise NotSupported("closing windows is not supported on this desktop")

    def move_window_to_workspace(self, window: Window, workspace: str | int) -> None:
        raise NotSupported("moving windows between workspaces is not supported here")

    def set_fullscreen(self, window: Window, on: bool = True) -> None:
        raise NotSupported("fullscreen toggle not supported here")

    def set_floating(self, window: Window, on: bool = True) -> None:
        raise NotSupported("floating windows not supported here")

    def resize_window(self, window: Window, width: int, height: int) -> None:
        raise NotSupported("resizing windows not supported here")

    def move_window(self, window: Window, x: int, y: int) -> None:
        raise NotSupported("moving windows not supported here")

    # Workspaces ---------------------------------------------------------
    def list_workspaces(self) -> list[dict[str, Any]]:
        raise NotSupported("listing workspaces not supported here")

    def current_workspace(self) -> str | int | None:
        return None

    @abstractmethod
    def switch_workspace(self, workspace: str | int) -> None: ...

    # Screen -------------------------------------------------------------
    @abstractmethod
    def monitors(self) -> list[Monitor]: ...

    def screen_size(self) -> tuple[int, int]:
        mons = self.monitors()
        focused = next((m for m in mons if m.focused), mons[0] if mons else None)
        return (focused.width, focused.height) if focused else (1920, 1080)

    # Session ------------------------------------------------------------
    def lock_screen(self) -> None:
        raise NotSupported("lock screen not supported here")

    def launch(self, command: str) -> None:
        """Launch an app detached from Incanta (default: setsid + Popen)."""
        import shlex
        import subprocess

        subprocess.Popen(
            shlex.split(command),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def find_windows(self, query: str) -> list[Window]:
        """Fuzzy-find windows by app id or title, best match first."""
        from rapidfuzz import fuzz

        q = query.lower().strip()
        scored = []
        for w in self.list_windows():
            s = max(
                fuzz.partial_ratio(q, w.app_id.lower()) + (15 if q in w.app_id.lower() else 0),
                fuzz.partial_ratio(q, w.title.lower()),
            )
            if s >= 60:
                scored.append((s, w))
        scored.sort(key=lambda t: t[0], reverse=True)
        return [w for _, w in scored]
