"""Keyboard / mouse injection interface.

Backends: ydotool (any Wayland/X11, needs uinput), wtype (wlroots keyboard),
xdotool (X11), and the desktop's own IPC where it is better (e.g. Hyprland
``dispatch movecursor``). ``incanta.input.get_input()`` picks the best available.

Coordinates are absolute logical pixels in the global layout (same space as
``Window.x/y`` and screenshots taken at scale 1).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Literal

Button = Literal["left", "right", "middle"]


class InputBackend(ABC):
    name: str = "none"

    @classmethod
    @abstractmethod
    def available(cls) -> bool: ...

    @abstractmethod
    def type_text(self, text: str) -> None: ...

    @abstractmethod
    def key(self, combo: str) -> None:
        """Press a combo like 'ctrl+shift+t', 'Return', 'super+1', 'XF86AudioPlay'."""

    @abstractmethod
    def move(self, x: int, y: int) -> None: ...

    @abstractmethod
    def click(self, x: int | None = None, y: int | None = None, button: Button = "left", count: int = 1) -> None: ...

    @abstractmethod
    def scroll(self, direction: Literal["up", "down", "left", "right"], amount: int = 3) -> None: ...

    def drag(self, x1: int, y1: int, x2: int, y2: int) -> None:
        raise NotImplementedError
