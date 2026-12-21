"""Background watches: process exit, download completion, battery level.

Each watch is an asyncio task tracked in ``WATCHES`` so tools can list and
cancel them. They announce through ``incanta.watchers.reminders.announce``.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

import psutil

from incanta.watchers.reminders import announce

log = logging.getLogger("incanta.watchers")

PARTIAL_SUFFIXES = (".crdownload", ".part", ".partial", ".download", ".opdownload", ".tmp", ".!qb", ".aria2")


@dataclass
class Watch:
    id: str
    description: str
    task: asyncio.Task | None = None
    started: float = field(default_factory=time.time)


WATCHES: dict[str, Watch] = {}
_ids = itertools.count(1)


def _register(description: str, coro) -> Watch:
    wid = f"w{next(_ids)}"
    w = Watch(wid, description)
    task = asyncio.get_running_loop().create_task(coro, name=f"incanta-watch-{wid}")
    w.task = task
    WATCHES[wid] = w
    task.add_done_callback(lambda _t, wid=wid: WATCHES.pop(wid, None))
    return w


def cancel_watch(query: str) -> list[Watch]:
    q = query.strip().lower()
    hits = [w for w in WATCHES.values() if q in {"all", w.id} or (q and q in w.description.lower())]
    for w in hits:
        if w.task:
            w.task.cancel()
        WATCHES.pop(w.id, None)
    return hits


# ---------------------------------------------------------------------------
# Process exit
# ---------------------------------------------------------------------------


def find_processes(name_or_pid: str) -> list[psutil.Process]:
    target = str(name_or_pid).strip()
    if target.isdigit():
        try:
            return [psutil.Process(int(target))]
        except psutil.NoSuchProcess:
            return []
    low = target.lower()
    out = []
    for p in psutil.process_iter(["name", "cmdline"]):
        try:
            name = (p.info.get("name") or "").lower()
            cmd = " ".join(p.info.get("cmdline") or []).lower()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if p.pid == psutil.Process().pid:
            continue
        if name == low or low in name or (len(low) > 3 and low in cmd):
            out.append(p)
    return out


async def _watch_processes(procs: list[psutil.Process], label: str, interval: float) -> None:
    started = time.time()
    while True:
        alive = [p for p in procs if p.is_running() and p.status() != psutil.STATUS_ZOMBIE]
        if not alive:
            break
        await asyncio.sleep(interval)
    took = time.time() - started
    from incanta.watchers.timeparse import humanize_delta

    await announce(f"{label} has finished (watched for {humanize_delta(took)}).", title="Process finished")


def watch_process(name_or_pid: str, interval: float = 2.0) -> Watch:
    procs = find_processes(name_or_pid)
    if not procs:
        raise LookupError(f"No running process matches '{name_or_pid}'.")
    label = procs[0].name() if len(procs) == 1 else f"{name_or_pid} ({len(procs)} processes)"
    return _register(f"process {label} exits", _watch_processes(procs, label, interval))


# ---------------------------------------------------------------------------
# Downloads
# ---------------------------------------------------------------------------


def _snapshot(folder: Path) -> dict[str, tuple[int, float]]:
    out = {}
    try:
        for p in folder.iterdir():
            try:
                st = p.stat()
                out[p.name] = (st.st_size, st.st_mtime)
            except OSError:
                continue
    except OSError:
        pass
    return out


def _is_partial(name: str) -> bool:
    return name.lower().endswith(PARTIAL_SUFFIXES)


async def _watch_downloads(folder: Path, interval: float, timeout: float, continuous: bool = False) -> None:
    deadline = time.time() + timeout
    before = _snapshot(folder)
    seen_partial = any(_is_partial(n) for n in before)
    stable_rounds = 0
    last = before
    while time.time() < deadline:
        await asyncio.sleep(interval)
        now = _snapshot(folder)
        partials = [n for n in now if _is_partial(n)]
        new_files = [n for n in now if n not in before and not _is_partial(n)]
        if partials:
            seen_partial = True
            stable_rounds = 0
        elif seen_partial or new_files:
            # nothing in progress; wait until sizes stop changing
            stable_rounds = stable_rounds + 1 if now == last else 0
            if stable_rounds >= 2:
                names = new_files or [n for n in now if now[n] != before.get(n)]
                names = [n for n in names if not _is_partial(n)]
                shown = ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")
                await announce(f"Download complete: {shown or 'files in ' + folder.name}.", title="Download complete")
                if not continuous:
                    return
                before, seen_partial, stable_rounds = now, False, 0
        last = now
    if not continuous:
        await announce(f"Stopped watching {folder} - no download finished in time.", title="Downloads")


def watch_downloads(folder: str = "~/Downloads", interval: float = 3.0, timeout: float = 6 * 3600,
                    continuous: bool = False) -> Watch:
    path = Path(folder).expanduser()
    if not path.is_dir():
        raise LookupError(f"{path} is not a folder.")
    return _register(f"downloads in {path}", _watch_downloads(path, interval, timeout, continuous))


# ---------------------------------------------------------------------------
# Battery
# ---------------------------------------------------------------------------


async def _watch_battery(threshold: int, interval: float, repeat: bool) -> None:
    warned = False
    while True:
        b = psutil.sensors_battery()
        if b is None:
            return
        if not b.power_plugged and b.percent <= threshold and not warned:
            mins = ""
            if b.secsleft not in (psutil.POWER_TIME_UNLIMITED, psutil.POWER_TIME_UNKNOWN) and b.secsleft > 0:
                mins = f", about {int(b.secsleft // 60)} minutes left"
            await announce(f"Battery is at {int(b.percent)}%{mins}. Plug in soon.", title="Battery low", urgency="critical")
            warned = True
            if not repeat:
                return
        elif b.power_plugged or b.percent > threshold + 3:
            warned = False
        await asyncio.sleep(interval)


def watch_battery(threshold: int = 20, interval: float = 60.0, repeat: bool = True) -> Watch:
    if psutil.sensors_battery() is None:
        raise LookupError("No battery found on this machine.")
    for w in list(WATCHES.values()):
        if w.description.startswith("battery below"):
            cancel_watch(w.id)
    return _register(f"battery below {threshold}%", _watch_battery(int(threshold), interval, repeat))
