"""Battery, power profiles, sleep/shutdown and keep-awake."""

from __future__ import annotations

import os
import re
import signal
from pathlib import Path
from typing import Any

from incanta.system import _util
from incanta.system._util import CommandError

SYS_POWER = Path("/sys/class/power_supply")


def battery() -> dict[str, Any] | None:
    """None when the machine has no battery."""
    info: dict[str, Any] = {}
    if _util.which("upower"):
        devs = _util.run(["upower", "-e"]).out.split()
        bat = next((d for d in devs if "battery_BAT" in d or "/battery_" in d and "DisplayDevice" not in d), None)
        if bat:
            out = _util.run(["upower", "-i", bat]).out
            info = parse_upower(out)
    if not info:
        bats = sorted(SYS_POWER.glob("BAT*")) if SYS_POWER.exists() else []
        if not bats:
            return None
        b = bats[0]

        def rd(name: str) -> str:
            try:
                return (b / name).read_text().strip()
            except OSError:
                return ""

        cap = rd("capacity")
        if not cap:
            return None
        info = {"percent": int(cap), "state": rd("status").lower() or "unknown"}
    info["plugged"] = info.get("state") in {"charging", "fully-charged", "full", "pending-charge", "not charging"}
    return info


def parse_upower(out: str) -> dict[str, Any]:
    def grab(key: str) -> str | None:
        m = re.search(rf"^\s*{re.escape(key)}:\s*(.+)$", out, re.M)
        return m.group(1).strip() if m else None

    pct = grab("percentage")
    if pct is None:
        return {}
    info: dict[str, Any] = {"percent": round(float(pct.rstrip("%"))), "state": grab("state") or "unknown"}
    for key, name in (("time to empty", "time_to_empty"), ("time to full", "time_to_full")):
        v = grab(key)
        if v:
            info[name] = v
    cap = grab("capacity")
    if cap:
        info["health"] = round(float(cap.rstrip("%")))
    rate = grab("energy-rate")
    if rate:
        info["watts"] = round(float(rate.split()[0]), 1)
    return info


def describe_battery(b: dict[str, Any] | None) -> str:
    if b is None:
        return "This computer has no battery; it's on mains power."
    s = f"Battery is at {b['percent']}%"
    st = b.get("state", "")
    if st == "charging":
        s += ", charging" + (f", full in {b['time_to_full']}" if b.get("time_to_full") else "")
    elif st == "discharging":
        s += ", on battery" + (f", about {b['time_to_empty']} left" if b.get("time_to_empty") else "")
    elif st in {"fully-charged", "full"}:
        s += ", fully charged"
    elif st == "pending-charge" or st == "not charging":
        s += ", plugged in but not charging (charge limit)"
    return s + "."


# ---------------------------------------------------------------------------
# Power profiles
# ---------------------------------------------------------------------------

def get_profile() -> tuple[str, list[str]]:
    _util.need("powerprofilesctl")
    cur = _util.check(["powerprofilesctl", "get"]).strip()
    profiles = re.findall(r"^\s*\*?\s*([\w-]+):\s*$", _util.run(["powerprofilesctl", "list"]).out, re.M)
    return cur, profiles


def set_profile(name: str) -> str:
    _, profiles = get_profile()
    aliases = {"battery": "power-saver", "saver": "power-saver", "eco": "power-saver", "save power": "power-saver",
               "performance": "performance", "fast": "performance", "max": "performance",
               "normal": "balanced", "default": "balanced", "balanced": "balanced"}
    target = aliases.get(name.lower().strip()) or _util.best_match(name, profiles, cutoff=50)
    if not target or (profiles and target not in profiles):
        raise CommandError(f"Unknown power profile '{name}'. Available: {', '.join(profiles)}.")
    _util.check(["powerprofilesctl", "set", target])
    return target


# ---------------------------------------------------------------------------
# Sleep / shutdown
# ---------------------------------------------------------------------------

def power_action(action: str, delay_minutes: int = 0) -> str:
    action = {"shutdown": "poweroff", "power off": "poweroff", "restart": "reboot", "sleep": "suspend"}.get(action, action)
    if action not in {"suspend", "hibernate", "reboot", "poweroff"}:
        raise CommandError(f"Unknown power action {action}")
    if delay_minutes and action in {"reboot", "poweroff"}:
        flag = "-r" if action == "reboot" else "-P"
        _util.check(["shutdown", flag, f"+{int(delay_minutes)}"])
        return f"scheduled {action} in {delay_minutes} minutes"
    tool = "systemctl" if _util.which("systemctl") else "loginctl"
    _util.check([tool, action])
    return action


def cancel_shutdown() -> None:
    _util.check(["shutdown", "-c"])


# ---------------------------------------------------------------------------
# Keep awake
# ---------------------------------------------------------------------------

def _inhibit_file() -> Path:
    from incanta.config import get_config

    return get_config().state_dir / "keep_awake.pid"


def keep_awake(minutes: int) -> int:
    """Block idle/sleep for N minutes using systemd-inhibit. Returns the pid."""
    _util.need("systemd-inhibit")
    stop_keep_awake()
    secs = max(1, int(minutes)) * 60
    pid = _util.spawn(["systemd-inhibit", "--what=idle:sleep", "--who=Incanta", "--why=Keep awake requested",
                       "--mode=block", "sleep", str(secs)])
    _inhibit_file().write_text(str(pid))
    return pid


def stop_keep_awake() -> bool:
    f = _inhibit_file()
    if not f.exists():
        return False
    try:
        pid = int(f.read_text().strip())
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace")
        if "systemd-inhibit" in cmd and "Incanta" in cmd:  # only ever kill our own inhibitor
            os.kill(pid, signal.SIGTERM)
            return True
    except (OSError, ValueError):
        pass
    finally:
        f.unlink(missing_ok=True)
    return False
