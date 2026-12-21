"""Processes: top consumers, fuzzy lookup, and careful termination."""

from __future__ import annotations

import os
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field

import psutil

from incanta.system import _util
from incanta.system._util import CommandError

PROTECTED = re.compile(
    r"^(systemd.*|init|x?org|xwayland|hyprland|\.?hyprland-wrapped|kwin.*|gnome-shell|plasmashell|sway|mutter|"
    r"pipewire.*|wireplumber|pulseaudio|dbus.*|sddm.*|gdm.*|lightdm|ly|sshd|networkmanager|wpa_supplicant|"
    r"iwd|polkit.*|login|agetty|xdg-desktop-portal.*|niri|river|labwc|weston|cosmic-comp|quickshell|qs|"
    r"gnome-session.*|ksmserver|kded\d*|uwsm|greetd|seatd|elogind|udevd|systemd-udevd|incanta)$",
    re.I,
)


@dataclass
class ProcGroup:
    name: str
    pids: list[int] = field(default_factory=list)
    cpu: float = 0.0
    rss: int = 0

    def to_dict(self) -> dict:
        return {"name": self.name, "count": len(self.pids), "cpu": round(self.cpu, 1),
                "memory": _util.human_bytes(self.rss), "rss": self.rss, "pids": self.pids[:20]}


def _sample(interval: float = 0.6) -> list[psutil.Process]:
    procs = []
    for p in psutil.process_iter(["pid", "name", "username", "memory_info", "cmdline"]):
        try:
            p.cpu_percent(None)
            procs.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    time.sleep(interval)
    return procs


def _app_name(p: psutil.Process) -> str:
    name = p.info.get("name") or ""
    cmd = p.info.get("cmdline") or []
    if name in {"python", "python3", "node", "java", "electron", "bash", "sh"} and len(cmd) > 1:
        tail = os.path.basename(next((c for c in cmd[1:] if not c.startswith("-")), name))
        return f"{name} {tail}"[:40]
    return re.sub(r"(-bin|-wrapped|\.bin)$", "", name)


def top(n: int = 5, by: str = "cpu", group: bool = True, interval: float = 0.6) -> list[ProcGroup]:
    procs = _sample(interval)
    groups: dict[str, ProcGroup] = defaultdict(lambda: ProcGroup(""))
    ncpu = psutil.cpu_count() or 1
    for p in procs:
        try:
            cpu = p.cpu_percent(None) / ncpu
            rss = p.info["memory_info"].rss if p.info.get("memory_info") else 0
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        key = _app_name(p) if group else f"{_app_name(p)}[{p.pid}]"
        g = groups[key]
        g.name = key
        g.pids.append(p.pid)
        g.cpu += cpu
        g.rss += rss
    key = (lambda g: g.cpu) if by == "cpu" else (lambda g: g.rss)
    return sorted(groups.values(), key=key, reverse=True)[:n]


def find(name: str) -> list[psutil.Process]:
    """Processes owned by the current user whose name/command matches ``name``."""
    me = os.getpid()
    ancestors = {me}
    try:
        ancestors |= {p.pid for p in psutil.Process(me).parents()}
    except psutil.Error:
        pass
    uid = os.getuid()
    cands = []
    for p in psutil.process_iter(["pid", "name", "uids", "cmdline", "exe"]):
        try:
            if p.pid in ancestors or p.pid <= 2 or not p.info.get("cmdline"):
                continue
            cands.append(p)
        except psutil.Error:
            continue
    q = name.lower().strip()

    def label(p: psutil.Process) -> str:
        exe = os.path.basename(p.info.get("exe") or "")
        return f"{p.info.get('name') or ''} {exe}"

    exact = [p for p in cands if q in {(p.info.get("name") or "").lower(),
                                       os.path.basename(p.info.get("exe") or "").lower(),
                                       _app_name(p).lower()}]
    hits = exact or _util.rank(name, cands, key=label, cutoff=80)
    if not exact and hits:
        top_name = (hits[0].info.get("name") or "").lower()
        hits = [p for p in hits if (p.info.get("name") or "").lower() == top_name]
    out = []
    for p in hits:
        uids = p.info.get("uids")
        if uids and uids.real != uid and uid != 0:
            continue
        out.append(p)
    return out


def plan_kill(name: str) -> tuple[str, list[int]]:
    """Resolve a spoken name to (process name, pids) or raise if unsafe."""
    procs = find(name)
    if not procs:
        raise CommandError(f"No running program of yours matches '{name}'.")
    pname = procs[0].info.get("name") or name
    if PROTECTED.match(pname) or any(PROTECTED.match(p.info.get("name") or "") for p in procs):
        raise CommandError(f"I won't kill {pname}: it's part of your desktop session or the system, "
                           "and killing it could log you out or crash the machine.")
    return pname, sorted(p.pid for p in procs)


def kill(pids: list[int], force: bool = False, wait: float = 3.0) -> tuple[list[int], list[int]]:
    """SIGTERM (or SIGKILL) the given pids. Returns (gone, still_alive)."""
    procs = []
    for pid in pids:
        try:
            p = psutil.Process(pid)
            if PROTECTED.match(p.name()):
                continue
            p.kill() if force else p.terminate()
            procs.append(p)
        except psutil.NoSuchProcess:
            pass
        except psutil.AccessDenied:
            continue
    gone, alive = psutil.wait_procs(procs, timeout=wait)
    return [p.pid for p in gone], [p.pid for p in alive]
