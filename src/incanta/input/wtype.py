"""wtype backend: virtual-keyboard protocol on wlroots compositors (Hyprland, sway, river...).

Keyboard only, but handles any Unicode text natively. Pointer moves use the
compositor's cursor warp when available; clicks/scrolls need ydotool.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable
from typing import Literal

from incanta.input.base import Button, InputBackend
from incanta.input.keys import InputError, wtype_args

NO_POINTER = (
    "wtype can only type; clicking and scrolling need ydotool: "
    "run `systemctl --user enable --now ydotool` and set input.backend = \"ydotool\" (or \"auto\")"
)


class WtypeInput(InputBackend):
    name = "wtype"

    def __init__(self, type_delay_ms: int = 6, move_cursor: Callable[[int, int], None] | None = None) -> None:
        self.type_delay_ms = type_delay_ms
        self.move_cursor = move_cursor

    @classmethod
    def available(cls) -> bool:
        return bool(shutil.which("wtype")) and bool(os.environ.get("WAYLAND_DISPLAY"))

    def _run(self, *args: str, timeout: float = 30) -> None:
        if not shutil.which("wtype"):
            raise InputError("wtype is not installed")
        try:
            p = subprocess.run(["wtype", *args], capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as e:
            raise InputError("wtype timed out") from e
        if p.returncode != 0:
            msg = (p.stderr or "").strip()
            if "virtual keyboard" in msg.lower() or "compositor" in msg.lower():
                raise InputError("this compositor doesn't support wtype's virtual keyboard; use ydotool instead")
            raise InputError(f"wtype failed: {msg or p.returncode}")

    def type_text(self, text: str) -> None:
        if text:
            self._run("-d", str(self.type_delay_ms), "--", text, timeout=max(10, len(text) * 0.05))

    def key(self, combo: str) -> None:
        self._run(*wtype_args(combo))

    def move(self, x: int, y: int) -> None:
        if self.move_cursor is None:
            raise InputError(NO_POINTER)
        self.move_cursor(int(x), int(y))

    def click(self, x: int | None = None, y: int | None = None, button: Button = "left", count: int = 1) -> None:
        raise InputError(NO_POINTER)

    def scroll(self, direction: Literal["up", "down", "left", "right"], amount: int = 3) -> None:
        raise InputError(NO_POINTER)

    def drag(self, x1: int, y1: int, x2: int, y2: int) -> None:
        raise InputError(NO_POINTER)
