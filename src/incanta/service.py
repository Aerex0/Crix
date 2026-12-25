"""`incanta service`: run Incanta in the background as a systemd user service.

    incanta service install [--no-mic]   write the unit, start it now and at every login
    incanta service status | start | stop | restart | logs | uninstall
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

UNIT = "incanta.service"
UNIT_DIR = Path.home() / ".config" / "systemd" / "user"


def unit_text(executable: str, run_args: list[str]) -> str:
    command = " ".join([executable, "run", *run_args])
    return f"""[Unit]
Description=Incanta desktop assistant
After=pipewire.service wireplumber.service graphical-session.target ydotool.service
Wants=ydotool.service
PartOf=graphical-session.target

[Service]
Type=simple
ExecStart={command}
Restart=on-failure
RestartSec=3
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=graphical-session.target
"""


def incanta_executable() -> str:
    return str(Path(sys.executable).with_name("incanta"))


def _systemctl(*args: str) -> int:
    return subprocess.call(["systemctl", "--user", *args])


def install(no_mic: bool, unit_dir: Path = UNIT_DIR) -> int:
    unit_dir.mkdir(parents=True, exist_ok=True)
    (unit_dir / UNIT).write_text(unit_text(incanta_executable(), ["--no-mic"] if no_mic else []))
    _systemctl("daemon-reload")
    code = _systemctl("enable", "--now", UNIT)
    if code == 0:
        print("Incanta is running in the background and will start at every login.")
    return code


def uninstall(unit_dir: Path = UNIT_DIR) -> int:
    _systemctl("disable", "--now", UNIT)
    (unit_dir / UNIT).unlink(missing_ok=True)
    return _systemctl("daemon-reload")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="incanta service", description="Run Incanta in the background.")
    p.add_argument("action", choices=["install", "uninstall", "status", "start", "stop", "restart", "logs"])
    p.add_argument("--no-mic", action="store_true", help="install without voice: commands are typed into the orb")
    args = p.parse_args(argv)
    if args.action == "install":
        return install(args.no_mic)
    if args.action == "uninstall":
        return uninstall()
    if args.action == "logs":
        return subprocess.call(["journalctl", "--user", "-u", UNIT, "-f", "-n", "100"])
    if args.action == "status":
        return _systemctl("status", "--no-pager", UNIT)
    return _systemctl(args.action, UNIT)
