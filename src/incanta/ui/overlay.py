"""`incanta overlay`: launch the floating pill (GTK) under the system Python.

The pill needs PyGObject + GTK 3 (+ gtk-layer-shell), which usually live in the
distro Python rather than Incanta's venv, so it runs as a separate process
(``overlay_app.py``, stdlib + gi only) that follows the dashboard server's
``/events`` stream. Runtimes can call :func:`spawn` to start it alongside.

Config (``[ui.overlay]``): enabled, python, size, width, idle_opacity, card_seconds,
companion (the full-screen companion cursor, guide ink and countdown pill; on by default).

``incanta overlay --open-input`` asks the running pill to open its text box (bind it to a hotkey).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

APP = Path(__file__).with_name("overlay_app.py")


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
    size: int = 56,
    width: int = 460,
    idle_opacity: float = 0.55,
    card_seconds: float = 12.0,
    extra: list[str] | None = None,
) -> list[str]:
    cmd = [python, str(APP), "--url", url, "--size", str(size), "--width", str(width),
           "--idle-opacity", str(idle_opacity), "--card-seconds", str(card_seconds)]
    if token:
        cmd += ["--token", token]
    return cmd + list(extra or [])


def open_input(url: str, token: str | None = None) -> bool:
    """Ask the running pill to open its text box with keyboard focus."""
    target = url.rstrip("/") + "/api/ui" + (f"?token={token}" if token else "")
    request = urllib.request.Request(target, data=json.dumps({"action": "open_input"}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            return response.status == 200
    except OSError:
        return False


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
        size=int(s.get("size", 56)),
        width=int(s.get("width", 460)),
        idle_opacity=float(s.get("idle_opacity", 0.55)),
        card_seconds=float(s.get("card_seconds", 12.0)),
        extra=[] if s.get("companion", True) else ["--no-companion"],
    )
    return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, start_new_session=True)


def main(argv: list[str] | None = None) -> int:
    s = _settings()
    p = argparse.ArgumentParser(prog="incanta overlay", description="Floating pill that shows what Incanta hears, thinks and does.")
    p.add_argument("--url", default=f"http://127.0.0.1:{s.get('_port', 7777)}", help="Incanta server (started by `incanta run` or `incanta serve`)")
    p.add_argument("--token", default=s.get("_token"))
    p.add_argument("--open-input", action="store_true", help="open the running pill's text box, for a hotkey")
    p.add_argument("--size", type=int, default=int(s.get("size", 56)))
    p.add_argument("--width", type=int, default=int(s.get("width", 460)))
    p.add_argument("--idle-opacity", type=float, default=float(s.get("idle_opacity", 0.55)))
    p.add_argument("--card-seconds", type=float, default=float(s.get("card_seconds", 12.0)))
    p.add_argument("--python", default=s.get("python"), help="interpreter with PyGObject (default /usr/bin/python3)")
    p.add_argument("--no-layer-shell", action="store_true", help="use a normal keep-above window")
    p.add_argument("--demo", action="store_true", help="play a demo sequence without a server")
    p.add_argument("--no-companion", action="store_true", default=s.get("companion", True) is False,
                   help="only the pill: no companion cursor, ink or countdown pill")
    args = p.parse_args(argv)
    if args.open_input:
        if open_input(args.url, args.token):
            return 0
        print("Incanta is not running; start it with `incanta service start`.", file=sys.stderr)
        return 1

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
    cmd = build_command(args.url, python=py, token=args.token, size=args.size, width=args.width,
                        idle_opacity=args.idle_opacity, card_seconds=args.card_seconds, extra=extra)
    os.execv(cmd[0], cmd)
    return 0  # pragma: no cover
