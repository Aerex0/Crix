"""Keyboard / mouse injection.

    from incanta.input import get_input
    inp = get_input()          # cached: YdotoolInput, WtypeInput, XdotoolInput or NullInput
    inp.key("ctrl+shift+t"); inp.type_text("héllo"); inp.click(400, 300)

Selection (config ``input.backend`` = auto|ydotool|wtype|xdotool):
  1. ydotool when ``ydotoold``'s socket exists,
  2. xdotool on X11,
  3. wtype on Wayland (keyboard only),
  4. ydotool anyway if installed (its errors explain how to start the daemon),
  5. NullInput whose every call explains what to install.

Pointer moves go through the desktop's own cursor warp when it has one
(Hyprland ``movecursor``, sway ``seat cursor set``), which is exact under
scaling. ``get_input()`` returns the backend wrapped in the input guard
(``incanta.input.guard``): kill switch, takeover pause, companion cursor and
optional human-like glide; ``input.guard = false`` turns it off.

Non-ASCII text that the backend can't type is pasted through the clipboard,
and the previous clipboard is restored afterwards.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from functools import lru_cache

from incanta.input.base import Button, InputBackend
from incanta.input.keys import InputError

log = logging.getLogger("incanta.input")

BACKENDS = ("ydotool", "wtype", "xdotool")

TERMINALS = {
    "foot", "footclient", "kitty", "alacritty", "wezterm", "org.wezfurlong.wezterm", "ghostty", "com.mitchellh.ghostty",
    "gnome-terminal", "gnome-terminal-server", "org.gnome.terminal", "org.gnome.ptyxis", "ptyxis", "org.gnome.console",
    "kgx", "konsole", "org.kde.konsole", "xterm", "urxvt", "st", "st-256color", "terminator", "tilix",
    "xfce4-terminal", "lxterminal", "terminology", "rio", "contour", "blackbox", "com.raggesilver.blackbox",
}


def _cfg(key: str, default):
    try:
        from incanta.config import get_config

        return get_config().get(key, default)
    except Exception:  # noqa: BLE001
        return default


# ---------------------------------------------------------------------------
# Clipboard
# ---------------------------------------------------------------------------

def _wayland() -> bool:
    return bool(os.environ.get("WAYLAND_DISPLAY")) and bool(shutil.which("wl-copy"))


def clipboard_read() -> tuple[str, bytes] | None:
    """Return (mime type, data) of the current clipboard, or None if empty/unavailable."""
    try:
        if _wayland():
            types = subprocess.run(["wl-paste", "--list-types"], capture_output=True, text=True, timeout=2)
            if types.returncode != 0 or not types.stdout.strip():
                return None
            avail = types.stdout.split()
            mime = next((t for t in ("text/plain;charset=utf-8", "UTF8_STRING", "text/plain", "image/png") if t in avail), avail[0])
            data = subprocess.run(["wl-paste", "--no-newline", "--type", mime], capture_output=True, timeout=2)
            return (mime, data.stdout) if data.returncode == 0 else None
        if shutil.which("xclip"):
            data = subprocess.run(["xclip", "-selection", "clipboard", "-o"], capture_output=True, timeout=2)
            return ("text/plain", data.stdout) if data.returncode == 0 else None
    except (subprocess.TimeoutExpired, OSError):
        return None
    return None


def clipboard_write(data: str | bytes, mime: str | None = None) -> None:
    payload = data.encode() if isinstance(data, str) else data
    # wl-copy/xclip fork a server that keeps the selection alive: never capture their stdout.
    if _wayland():
        argv = ["wl-copy"] + (["--type", mime] if mime else [])
    elif shutil.which("xclip"):
        argv = ["xclip", "-selection", "clipboard", "-i"] + (["-t", mime] if mime else [])
    elif shutil.which("xsel"):
        argv = ["xsel", "--clipboard", "--input"]
    else:
        raise InputError("no clipboard tool found (install wl-clipboard on Wayland, or xclip on X11)")
    p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    p.communicate(payload, timeout=3)


def paste_combo_for_active() -> str:
    """ctrl+shift+v in terminals, ctrl+v elsewhere."""
    try:
        from incanta.desktop import get_desktop

        w = get_desktop().active_window()
        if w and w.app_id.lower() in TERMINALS:
            return "ctrl+shift+v"
    except Exception:  # noqa: BLE001
        pass
    return "ctrl+v"


def paste_text(text: str, backend: InputBackend | None = None, combo: str | None = None, restore: bool = True) -> None:
    """Put ``text`` on the clipboard, press paste, then restore the old clipboard."""
    inp = backend or get_input()
    saved = clipboard_read() if restore else None
    clipboard_write(text)
    time.sleep(0.05)
    inp.key(combo or paste_combo_for_active())
    if restore and saved is not None:
        # Give the target app time to request the clipboard before we swap it back.
        time.sleep(float(_cfg("input.paste_restore_delay", 0.4)))
        try:
            clipboard_write(saved[1], saved[0])
        except Exception as e:  # noqa: BLE001
            log.debug("clipboard restore failed: %s", e)


# ---------------------------------------------------------------------------
# Backend selection
# ---------------------------------------------------------------------------

class NullInput(InputBackend):
    name = "none"

    def __init__(self, reason: str) -> None:
        self.reason = reason

    @classmethod
    def available(cls) -> bool:
        return True

    def _fail(self, *a, **k):
        raise InputError(self.reason)

    type_text = key = move = click = scroll = drag = _fail  # type: ignore[assignment]


NO_BACKEND = (
    "no keyboard/mouse tool is available: install ydotool and run "
    "`systemctl --user enable --now ydotool` (works on every desktop), or wtype (wlroots) / xdotool (X11)"
)


def _cursor_mover() -> Callable[[int, int], None] | None:
    try:
        from incanta.desktop import get_desktop

        d = get_desktop()
    except Exception:  # noqa: BLE001
        return None
    return getattr(d, "move_cursor", None)


def _session_is_x11() -> bool:
    return os.environ.get("XDG_SESSION_TYPE", "").lower() == "x11" or (
        bool(os.environ.get("DISPLAY")) and not os.environ.get("WAYLAND_DISPLAY")
    )


def choose_backend(preferred: str = "auto") -> str:
    """Name of the backend to use: ydotool | wtype | xdotool | none."""
    from incanta.input.wtype import WtypeInput
    from incanta.input.xdotool import XdotoolInput
    from incanta.input.ydotool import YdotoolInput

    preferred = (preferred or "auto").lower()
    if preferred in BACKENDS:
        return preferred
    if YdotoolInput.available():
        return "ydotool"
    if _session_is_x11() and XdotoolInput.available():
        return "xdotool"
    if WtypeInput.available():
        return "wtype"
    if shutil.which("ydotool"):
        return "ydotool"
    if XdotoolInput.available():
        return "xdotool"
    return "none"


def make_backend(name: str) -> InputBackend:
    type_delay = int(_cfg("input.type_delay_ms", 6))
    if name == "ydotool":
        from incanta.input.ydotool import YdotoolInput

        inp = YdotoolInput(type_delay_ms=type_delay, key_delay_ms=int(_cfg("input.key_delay_ms", 12)), move_cursor=_cursor_mover())
        inp.paste = lambda text: paste_text(text, backend=inp)
        return inp
    if name == "wtype":
        from incanta.input.wtype import WtypeInput

        return WtypeInput(type_delay_ms=type_delay, move_cursor=_cursor_mover())
    if name == "xdotool":
        from incanta.input.xdotool import XdotoolInput

        return XdotoolInput(type_delay_ms=type_delay)
    return NullInput(NO_BACKEND)


def guarded(inner: InputBackend) -> InputBackend:
    """Wrap ``inner`` in the input guard (kill switch, takeover, companion, glide)."""
    from incanta.core.killswitch import remember_loop
    from incanta.input.guard import GuardedInput
    from incanta.input.pointer import choose_warp, desktop_warp

    remember_loop()
    warp_name, warp = choose_warp()
    _, read_pos = desktop_warp()
    log.info("pointer placement: %s, %s", warp_name, _cfg("input.pointer.motion", "teleport"))
    return GuardedInput(inner, warp=warp, read_pos=read_pos)


@lru_cache(maxsize=1)
def get_input() -> InputBackend:
    name = choose_backend(str(_cfg("input.backend", "auto")))
    log.info("input backend: %s", name)
    inner = make_backend(name)
    if not bool(_cfg("input.guard", True)):
        return inner
    try:
        return guarded(inner)
    except Exception:  # noqa: BLE001  (never lose input because a nicety failed)
        log.warning("input guard unavailable; posting unguarded", exc_info=True)
        return inner


def reset_input() -> None:
    get_input.cache_clear()


__all__ = [
    "TERMINALS",
    "Button",
    "InputBackend",
    "InputError",
    "NullInput",
    "choose_backend",
    "clipboard_read",
    "clipboard_write",
    "get_input",
    "guarded",
    "make_backend",
    "paste_text",
    "reset_input",
]
