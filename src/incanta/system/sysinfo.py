"""System information and the "why is my computer slow" diagnosis."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import Any

import psutil

from incanta.system import _util
from incanta.system.processes import top

REAL_FS = {"ext4", "ext3", "ext2", "btrfs", "xfs", "zfs", "f2fs", "vfat", "exfat", "ntfs", "ntfs3", "fuseblk",
           "jfs", "reiserfs", "bcachefs", "apfs", "hfsplus"}


def uptime_seconds() -> float:
    return time.time() - psutil.boot_time()


def memory() -> dict[str, Any]:
    vm = psutil.virtual_memory()
    sw = psutil.swap_memory()
    return {"total": vm.total, "available": vm.available, "used_percent": round(vm.percent),
            "swap_total": sw.total, "swap_used": sw.used, "swap_percent": round(sw.percent)}


def disks() -> list[dict[str, Any]]:
    out, seen = [], set()
    for part in psutil.disk_partitions(all=False):
        if part.fstype not in REAL_FS or part.device in seen:
            continue
        if part.mountpoint.startswith(("/snap", "/var/lib/docker", "/run/")):
            continue
        seen.add(part.device)
        try:
            u = psutil.disk_usage(part.mountpoint)
        except OSError:
            continue
        out.append({"mount": part.mountpoint, "device": part.device, "fstype": part.fstype,
                    "total": u.total, "free": u.free, "percent": round(u.percent)})
    return out


def temperatures() -> dict[str, float]:
    """Highest current temperature per sensor group (°C)."""
    try:
        temps = psutil.sensors_temperatures()
    except (AttributeError, OSError):
        return {}
    out: dict[str, float] = {}
    for name, entries in temps.items():
        vals = [e.current for e in entries if e.current and 0 < e.current < 130]
        if vals:
            out[name] = round(max(vals), 1)
    return out


def cpu_temp(temps: dict[str, float] | None = None) -> float | None:
    temps = temperatures() if temps is None else temps
    for key in ("coretemp", "k10temp", "zenpower", "cpu_thermal", "acpitz", "thinkpad"):
        if key in temps:
            return temps[key]
    return max(temps.values()) if temps else None


def throttle_count() -> int:
    total = 0
    for f in Path("/sys/devices/system/cpu").glob("cpu*/thermal_throttle/core_throttle_count"):
        try:
            total += int(f.read_text().strip())
        except (OSError, ValueError):
            pass
    return total


def failed_units() -> list[str]:
    units = []
    for scope in ([], ["--user"]):
        p = _util.run(["systemctl", *scope, "--failed", "--no-legend", "--plain", "--no-pager"], timeout=8)
        for line in p.out.splitlines():
            parts = line.split()
            if parts:
                units.append(parts[0].lstrip("●").strip() + (" (user)" if scope else ""))
    return [u for u in units if u]


def journal_errors(n: int = 20) -> list[str]:
    p = _util.run(["journalctl", "-p", "err", "-b", "-n", str(n), "--no-pager", "-o", "short", "-q"], timeout=10)
    return [ln for ln in p.out.splitlines() if ln.strip()]


def biggest_dirs(path: str, n: int = 10, timeout: float = 20) -> tuple[list[tuple[str, int]], bool]:
    """Largest immediate children of ``path`` via du. Returns (entries, complete)."""
    root = _util.user_path(path)
    if not root.is_dir():
        raise _util.CommandError(f"{root} is not a folder.")
    proc = subprocess.Popen(["du", "-x", "-d", "1", "-b", "--", str(root)], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True)
    complete = True
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
        complete = False
    entries = []
    for line in out.splitlines():
        size, _, p = line.partition("\t")
        if p and os.path.normpath(p) != str(root) and size.isdigit():
            entries.append((p, int(size)))
    entries.sort(key=lambda e: e[1], reverse=True)
    return entries[:n], complete


def overview() -> dict[str, Any]:
    load = os.getloadavg()
    return {
        "uptime": _util.human_duration(uptime_seconds()),
        "load": [round(x, 2) for x in load],
        "cpus": psutil.cpu_count() or 1,
        "cpu_percent": psutil.cpu_percent(interval=0.3),
        "memory": memory(),
        "disks": disks(),
        "temperatures": temperatures(),
    }


# ---------------------------------------------------------------------------
# Diagnosis
# ---------------------------------------------------------------------------

def diagnose() -> dict[str, Any]:
    """Look at everything that commonly makes a Linux desktop slow.

    Returns {"summary": 2-4 spoken sentences, "issues": [...], "details": {...}}.
    """
    ncpu = psutil.cpu_count() or 1
    cpu = psutil.cpu_percent(interval=None)
    top_cpu = top(4, by="cpu", interval=1.0)
    cpu = psutil.cpu_percent(interval=None) or cpu
    top_mem = top(4, by="mem", interval=0.0)
    load1, load5, _ = os.getloadavg()
    mem = memory()
    dsk = disks()
    temps = temperatures()
    ctemp = cpu_temp(temps)
    failed = failed_units()
    errors = journal_errors(30)
    iowait = getattr(psutil.cpu_times_percent(interval=0.3), "iowait", 0.0)
    try:
        freq = psutil.cpu_freq()
    except Exception:  # noqa: BLE001
        freq = None

    issues: list[tuple[int, str]] = []  # (severity 1-3, sentence)
    hog = top_cpu[0] if top_cpu else None
    if hog and hog.cpu >= 50 / max(ncpu / 4, 1) and hog.cpu >= 25:
        issues.append((3 if hog.cpu > 60 else 2, f"{hog.name} is using {hog.cpu:.0f}% of your CPU"))
    if load5 > ncpu * 1.5:
        issues.append((2, f"the system is overloaded (load {load5:.1f} on {ncpu} cores)"))
    elif cpu > 85:
        issues.append((2, f"the CPU is {cpu:.0f}% busy"))
    if mem["used_percent"] >= 90:
        hogm = top_mem[0] if top_mem else None
        issues.append((3, f"memory is {mem['used_percent']}% full"
                       + (f", mostly {hogm.name} with {_util.human_bytes(hogm.rss)}" if hogm else "")))
    elif mem["used_percent"] >= 80:
        issues.append((1, f"memory is {mem['used_percent']}% used"))
    if mem["swap_total"] and mem["swap_used"] > 1 << 30 and mem["swap_percent"] > 25:
        issues.append((2, f"{_util.human_bytes(mem['swap_used'])} of swap is in use, which slows everything down"))
    for d in dsk:
        small = d["total"] < 20 << 30 or d["mount"].startswith("/boot") or d["mount"] == "/efi"
        if d["percent"] >= 95 or (not small and d["free"] < 2 << 30):
            issues.append((3, f"the disk at {d['mount']} is almost full ({_util.human_bytes(d['free'])} free)"))
        elif d["percent"] >= 90:
            issues.append((1, f"the disk at {d['mount']} is {d['percent']}% full"))
    if iowait and iowait > 20:
        issues.append((2, f"the CPU spends {iowait:.0f}% of its time waiting for the disk"))
    if ctemp and ctemp >= 90:
        issues.append((3, f"the CPU is very hot ({ctemp:.0f}°C) and is probably throttling"))
    elif ctemp and ctemp >= 80:
        issues.append((1, f"the CPU is warm ({ctemp:.0f}°C)"))
    if freq and freq.max and freq.current and freq.current < freq.max * 0.4 and cpu > 50:
        issues.append((2, "the CPU is running at a low clock speed under load"))
    if failed:
        issues.append((1, f"{len(failed)} service{'s' * (len(failed) != 1)} failed ({', '.join(failed[:3])})"))

    issues.sort(key=lambda x: -x[0])
    if not issues:
        top_name = top_cpu[0].name if top_cpu else "nothing in particular"
        summary = (f"Your system looks healthy: CPU {cpu:.0f}% busy, memory {mem['used_percent']}% used, "
                   f"no full disks or failed services. The busiest program right now is {top_name}.")
    else:
        lead = issues[0][1]
        summary = f"The main problem: {lead}."
        rest = [s for _, s in issues[1:3]]
        if rest:
            summary += " Also, " + "; ".join(rest) + "."
        tip = None
        if hog and lead.startswith(hog.name):
            tip = f"Closing {hog.name} would help."
        elif lead.startswith("memory") and top_mem:
            tip = f"Closing {top_mem[0].name} would free the most memory."
        elif "almost full" in lead:
            tip = "I can find what's taking up the space."
        if tip:
            summary += " " + tip

    return {
        "summary": summary,
        "issues": [s for _, s in issues],
        "details": {
            "cpu_percent": cpu, "load": [round(load1, 2), round(load5, 2)], "cpus": ncpu, "iowait": iowait,
            "memory": mem, "disks": dsk, "cpu_temp": ctemp, "temperatures": temps,
            "throttle_count": throttle_count(),
            "top_cpu": [g.to_dict() for g in top_cpu], "top_memory": [g.to_dict() for g in top_mem],
            "failed_units": failed, "journal_errors": errors[-10:],
            "uptime": _util.human_duration(uptime_seconds()),
        },
    }
