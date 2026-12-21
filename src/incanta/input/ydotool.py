"""ydotool backend: kernel-level (/dev/uinput) input, works on any compositor.

Needs the ``ydotoold`` daemon. Absolute pointer moves through uinput are
distorted by pointer acceleration and output scaling, so when the desktop can
warp the cursor itself (Hyprland ``movecursor``, sway ``seat cursor set``,
X11 ``xdotool``) we use that and only *click* through ydotool.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from incanta.input.base import Button, InputBackend
from incanta.input.keys import InputError, is_plain_ascii, ydotool_args

_BUTTON = {"left": 0x00, "right": 0x01, "middle": 0x02}
DOWN, UP = 0x40, 0x80

HINT = (
    "ydotoold isn't running: run `systemctl --user enable --now ydotool` "
    "(your user must be in the `input` group so it can open /dev/uinput), "
    "or set input.backend to wtype/xdotool"
)


def socket_path() -> Path:
    env = os.environ.get("YDOTOOL_SOCKET")
    if env:
        return Path(env)
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime and (Path(runtime) / ".ydotool_socket").exists():
        return Path(runtime) / ".ydotool_socket"
    if Path("/tmp/.ydotool_socket").exists():
        return Path("/tmp/.ydotool_socket")
    return Path(runtime or "/tmp") / ".ydotool_socket"


def daemon_running() -> bool:
    return socket_path().exists()


class YdotoolInput(InputBackend):
    name = "ydotool"

    def __init__(
        self,
        type_delay_ms: int = 6,
        key_delay_ms: int = 12,
        move_cursor: Callable[[int, int], None] | None = None,
        paste: Callable[[str], None] | None = None,
    ) -> None:
        self.type_delay_ms = type_delay_ms
        self.key_delay_ms = key_delay_ms
        self.move_cursor = move_cursor
        self.paste = paste

    @classmethod
    def available(cls) -> bool:
        return bool(shutil.which("ydotool")) and daemon_running()

    def _run(self, *args: str, timeout: float = 30) -> None:
        if not shutil.which("ydotool"):
            raise InputError("ydotool is not installed (install the `ydotool` package)")
        if not daemon_running():
            raise InputError(HINT)
        env = dict(os.environ, YDOTOOL_SOCKET=str(socket_path()))
        try:
            p = subprocess.run(["ydotool", *args], capture_output=True, text=True, timeout=timeout, env=env)
        except subprocess.TimeoutExpired as e:
            raise InputError("ydotool timed out") from e
        out = (p.stderr or "") + (p.stdout or "")
        if p.returncode != 0 or "failed to connect socket" in out:
            if "socket" in out:
                raise InputError(HINT)
            raise InputError(f"ydotool failed: {out.strip().splitlines()[-1] if out.strip() else p.returncode}")

    # Keyboard ------------------------------------------------------------
    def type_text(self, text: str) -> None:
        if not text:
            return
        if not is_plain_ascii(text):
            if self.paste is None:
                raise InputError("can't type non-ASCII text with ydotool and no clipboard tool is available")
            self.paste(text)
            return
        self._run("type", "--key-delay", str(self.type_delay_ms), "--", text, timeout=max(10, len(text) * 0.05))

    def key(self, combo: str) -> None:
        self._run("key", "--key-delay", str(self.key_delay_ms), *ydotool_args(combo))

    # Pointer -------------------------------------------------------------------
    def move(self, x: int, y: int) -> None:
        if self.move_cursor is not None:
            self.move_cursor(int(x), int(y))
            time.sleep(0.02)
            return
        # Fallback: absolute through uinput (accurate only with flat accel and scale 1).
        self._run("mousemove", "--absolute", "-x", str(int(x)), "-y", str(int(y)))

    def click(self, x: int | None = None, y: int | None = None, button: Button = "left", count: int = 1) -> None:
        if x is not None and y is not None:
            self.move(x, y)
        code = _BUTTON.get(button, 0) | DOWN | UP
        self._run("click", "--repeat", str(max(1, int(count))), "--next-delay", "60", hex(code))

    def mouse_down(self, button: Button = "left") -> None:
        self._run("click", hex(_BUTTON.get(button, 0) | DOWN))

    def mouse_up(self, button: Button = "left") -> None:
        self._run("click", hex(_BUTTON.get(button, 0) | UP))

    def scroll(self, direction: Literal["up", "down", "left", "right"], amount: int = 3) -> None:
        n = max(1, int(amount))
        # REL_WHEEL > 0 scrolls up, REL_HWHEEL > 0 scrolls right.
        dx, dy = {"up": (0, n), "down": (0, -n), "left": (-n, 0), "right": (n, 0)}[direction]
        self._run("mousemove", "--wheel", "--", str(dx), str(dy))

    def drag(self, x1: int, y1: int, x2: int, y2: int) -> None:
        self.move(x1, y1)
        self.mouse_down()
        try:
            time.sleep(0.05)
            steps = 8
            for i in range(1, steps + 1):
                self.move(round(x1 + (x2 - x1) * i / steps), round(y1 + (y2 - y1) * i / steps))
                time.sleep(0.015)
        finally:
            self.mouse_up()
