"""`incanta overlay`: launch the GTK orb under the system Python.

The orb needs PyGObject + GTK 3 (+ gtk-layer-shell), which usually live in the
distro Python rather than Incanta's venv, so it runs as a separate process
(``overlay_app.py``, stdlib + gi only) that follows the dashboard server's
``/events`` stream. Runtimes can call :func:`spawn` to start it alongside.

Config (``[ui.overlay]``): enabled, python, corner, margin, size, width, idle_opacity,
companion (the full-screen companion cursor, guide ink and countdown pill; on by default).
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

APP = Path(__file__).with_name("overlay_app.py")
CORNERS = ["top-right", "top-left", "bottom-right", "bottom-left"]


def find_python(preferred: str | None = None) -> str | None:
    """A Python interpreter that can import gi (Gtk 3)."""
    candidates = [preferred, os.environ.get("INCANTA_OVERLAY_PYTHON"), "/usr/bin/python3", shutil.which("python3")]
    for py in candidates:
        if not py or not Path(py).exists():
            continue
        try:
            ok = subprocess.run(
                [py, "-c", "import gi; gi.require_version('Gtk','3.0'); from gi.repository import Gtk"],
                capture_output=True,
                timeout=10,
            ).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            ok = False
        if ok:
            return py
    return None


def build_command(
    url: str,
    *,
    python: str,
    token: str | None = None,
    corner: str = "top-right",
    margin: int = 18,
    size: int = 56,
    width: int = 300,
    idle_opacity: float = 0.55,
    extra: list[str] | None = None,
) -> list[str]:
    cmd = [python, str(APP), "--url", url, "--corner", corner, "--margin", str(margin), "--size", str(size),
           "--width", str(width), "--idle-opacity", str(idle_opacity)]
    if token:
        cmd += ["--token", token]
    return cmd + list(extra or [])


def _settings() -> dict:
    try:
        from incanta.config import get_config

        cfg = get_config()
        s = cfg.section("ui.overlay")
        s.setdefault("_port", cfg.get("ui.port", 7777))
        s.setdefault("_token", cfg.get("ui.token"))
        return s
    except Exception:  # noqa: BLE001
        return {"_port": 7777}


def spawn(url: str | None = None, token: str | None = None) -> subprocess.Popen | None:
    """Start the overlay in the background (used by `incanta run`). Returns None if GTK is unavailable."""
    s = _settings()
    if s.get("enabled") is False:
        return None
    py = find_python(s.get("python"))
    if py is None:
        return None
    cmd = build_command(
        url or f"http://127.0.0.1:{s['_port']}",
        python=py,
        token=token or s.get("_token"),
        corner=s.get("corner", "top-right"),
        margin=int(s.get("margin", 18)),
        size=int(s.get("size", 56)),
        width=int(s.get("width", 300)),
        idle_opacity=float(s.get("idle_opacity", 0.55)),
        extra=[] if s.get("companion", True) else ["--no-companion"],
    )
    return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, start_new_session=True)


def main(argv: list[str] | None = None) -> int:
    s = _settings()
    p = argparse.ArgumentParser(prog="incanta overlay", description="Floating orb that shows what Incanta hears, thinks and does.")
    p.add_argument("--url", default=f"http://127.0.0.1:{s.get('_port', 7777)}", help="Incanta server (started by `incanta run` or `incanta serve`)")
    p.add_argument("--token", default=s.get("_token"))
    p.add_argument("--corner", choices=CORNERS, default=s.get("corner", "top-right"))
    p.add_argument("--margin", type=int, default=int(s.get("margin", 18)))
    p.add_argument("--size", type=int, default=int(s.get("size", 56)))
    p.add_argument("--width", type=int, default=int(s.get("width", 300)))
    p.add_argument("--idle-opacity", type=float, default=float(s.get("idle_opacity", 0.55)))
    p.add_argument("--python", default=s.get("python"), help="interpreter with PyGObject (default /usr/bin/python3)")
    p.add_argument("--no-layer-shell", action="store_true", help="use a normal keep-above window")
    p.add_argument("--demo", action="store_true", help="play a demo sequence without a server")
    p.add_argument("--no-companion", action="store_true", default=s.get("companion", True) is False,
                   help="only the orb: no companion cursor, ink or countdown pill")
    args = p.parse_args(argv)

    py = find_python(args.python)
    if py is None:
        print(
            "incanta overlay needs PyGObject with GTK 3 in a system Python.\n"
            "  Arch:   sudo pacman -S python-gobject gtk3 gtk-layer-shell\n"
            "  Debian: sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-gtklayershell-0.1\n"
            "  Fedora: sudo dnf install python3-gobject gtk3 gtk-layer-shell",
            file=sys.stderr,
        )
        return 1
    extra = (["--no-layer-shell"] if args.no_layer_shell else []) + (["--demo"] if args.demo else []) \
        + (["--no-companion"] if args.no_companion else [])
    cmd = build_command(args.url, python=py, token=args.token, corner=args.corner, margin=args.margin, size=args.size,
                        width=args.width, idle_opacity=args.idle_opacity, extra=extra)
    os.execv(cmd[0], cmd)
    return 0  # pragma: no cover
