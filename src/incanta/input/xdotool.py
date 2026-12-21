"""xdotool backend for X11 sessions (does not work on native Wayland windows)."""

from __future__ import annotations

import os
import shutil
import subprocess
from typing import Literal

from incanta.input.base import Button, InputBackend
from incanta.input.keys import InputError, xdotool_combo

_BTN = {"left": "1", "middle": "2", "right": "3"}
_WHEEL = {"up": "4", "down": "5", "left": "6", "right": "7"}


class XdotoolInput(InputBackend):
    name = "xdotool"

    def __init__(self, type_delay_ms: int = 6) -> None:
        self.type_delay_ms = type_delay_ms

    @classmethod
    def available(cls) -> bool:
        return bool(shutil.which("xdotool")) and bool(os.environ.get("DISPLAY"))

    def _run(self, *args: str, timeout: float = 30) -> None:
        if not shutil.which("xdotool"):
            raise InputError("xdotool is not installed")
        try:
            p = subprocess.run(["xdotool", *args], capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as e:
            raise InputError("xdotool timed out") from e
        if p.returncode != 0:
            raise InputError(f"xdotool failed: {(p.stderr or '').strip() or p.returncode}")

    def type_text(self, text: str) -> None:
        if text:
            self._run("type", "--clearmodifiers", "--delay", str(self.type_delay_ms), "--", text,
                      timeout=max(10, len(text) * 0.05))

    def key(self, combo: str) -> None:
        self._run("key", "--clearmodifiers", xdotool_combo(combo))

    def move(self, x: int, y: int) -> None:
        self._run("mousemove", "--sync", str(int(x)), str(int(y)))

    def click(self, x: int | None = None, y: int | None = None, button: Button = "left", count: int = 1) -> None:
        if x is not None and y is not None:
            self.move(x, y)
        self._run("click", "--repeat", str(max(1, int(count))), "--delay", "60", _BTN.get(button, "1"))

    def scroll(self, direction: Literal["up", "down", "left", "right"], amount: int = 3) -> None:
        self._run("click", "--repeat", str(max(1, int(amount))), "--delay", "20", _WHEEL[direction])

    def drag(self, x1: int, y1: int, x2: int, y2: int) -> None:
        self.move(x1, y1)
        self._run("mousedown", "1")
        try:
            self._run("mousemove", "--sync", str(int(x2)), str(int(y2)))
        finally:
            self._run("mouseup", "1")
