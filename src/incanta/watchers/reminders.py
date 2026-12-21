"""Persistent timers and reminders that survive restarts.

Stored in ``<data_dir>/reminders.json``. A single asyncio loop sleeps until the
next due item, then announces it (speech via the runtime's ``announce``
callback, a ``notify`` BUS event, and optionally a desktop notification).
Reminders missed while Incanta was not running fire on the next start, marked
"missed".
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

from incanta.config import get_config
from incanta.core.events import BUS
from incanta.watchers.timeparse import humanize_delta, humanize_time, parse_duration, parse_when

log = logging.getLogger("incanta.reminders")

Announce = Callable[[str], Awaitable[None]]


@dataclass
class Reminder:
    id: str
    text: str
    due: float  # unix timestamp
    kind: str = "reminder"  # reminder | timer
    created: float = field(default_factory=lambda: datetime.now().timestamp())

    @property
    def due_dt(self) -> datetime:
        return datetime.fromtimestamp(self.due)

    def describe(self, now: datetime | None = None) -> str:
        now = now or datetime.now()
        left = self.due - now.timestamp()
        if self.kind == "timer":
            label = f"'{self.text}' timer" if self.text and self.text != "timer" else "timer"
            return f"[{self.id}] {label}: {humanize_delta(max(0, left))} left"
        return f"[{self.id}] {self.text} - {humanize_time(self.due_dt, now)}"


class ReminderStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (get_config().data_dir / "reminders.json")

    def load(self) -> list[Reminder]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except Exception:  # noqa: BLE001
            log.warning("reminders file unreadable; starting empty", exc_info=True)
            return []
        out = []
        for item in raw if isinstance(raw, list) else []:
            try:
                out.append(Reminder(**item))
            except TypeError:
                continue
        return sorted(out, key=lambda r: r.due)

    def save(self, items: list[Reminder]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(r) for r in items], indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def add(self, text: str, due: datetime, kind: str = "reminder") -> Reminder:
        items = self.load()
        r = Reminder(id=secrets.token_hex(2), text=text.strip() or kind, due=due.timestamp(), kind=kind)
        items.append(r)
        self.save(items)
        _wake()
        return r

    def remove(self, query: str) -> list[Reminder]:
        """Remove by id, by "all", or by fuzzy text match."""
        items = self.load()
        q = query.strip().lower().lstrip("[").rstrip("]")
        if q in {"all", "everything"}:
            hit = items
        else:
            hit = [r for r in items if r.id == q]
            if not hit and q in {"timer", "the timer"}:
                hit = [r for r in items if r.kind == "timer"][:1]
            if not hit:
                hit = [r for r in items if q and q in r.text.lower()]
            if not hit and q:
                from rapidfuzz import fuzz

                scored = sorted(((fuzz.partial_ratio(q, r.text.lower()), r) for r in items), key=lambda x: -x[0])
                hit = [scored[0][1]] if scored and scored[0][0] >= 70 else []
        keep = [r for r in items if r not in hit]
        if hit:
            self.save(keep)
            _wake()
        return hit

    def pop_due(self, now: float | None = None) -> list[Reminder]:
        now = now if now is not None else datetime.now().timestamp()
        items = self.load()
        due = [r for r in items if r.due <= now]
        if due:
            self.save([r for r in items if r.due > now])
        return due


# ---------------------------------------------------------------------------
# Scheduler loop
# ---------------------------------------------------------------------------

_wake_event: asyncio.Event | None = None
_task: asyncio.Task | None = None
_announce: Announce | None = None


def _wake() -> None:
    if _wake_event is not None:
        try:
            _wake_event.set()
        except RuntimeError:
            pass


def desktop_notify(title: str, body: str = "", urgency: str = "normal") -> None:
    """Fire-and-forget desktop notification (config ``watchers.desktop_notify``)."""
    if not get_config().get("watchers.desktop_notify", True) or not shutil.which("notify-send"):
        return
    try:
        subprocess.Popen(["notify-send", "-a", "Incanta", "-u", urgency, title, body],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


async def announce(text: str, *, title: str = "Incanta", urgency: str = "normal") -> None:
    """Deliver a proactive message through every channel the runtime gave us."""
    BUS.emit("notify", title=title, body=text, urgency=urgency, source="incanta")
    desktop_notify(title, text, urgency)
    if _announce is not None:
        try:
            await _announce(text)
        except Exception:  # noqa: BLE001
            log.exception("announce failed")


def _message(r: Reminder, missed: bool) -> str:
    if r.kind == "timer":
        label = "" if r.text in ("", "timer") else f" for {r.text}"
        return f"Your timer{label} is done."
    prefix = "Missed reminder" if missed else "Reminder"
    return f"{prefix}: {r.text}"


async def _loop(store: ReminderStore) -> None:
    global _wake_event
    _wake_event = asyncio.Event()
    while True:
        now = datetime.now().timestamp()
        for r in store.pop_due(now):
            missed = now - r.due > 120
            await announce(_message(r, missed), title="Timer" if r.kind == "timer" else "Reminder", urgency="critical")
        items = store.load()
        delay = min(60.0, max(0.2, items[0].due - datetime.now().timestamp())) if items else 60.0
        _wake_event.clear()
        try:
            await asyncio.wait_for(_wake_event.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass


def ensure_running(announce_fn: Announce | None = None, store: ReminderStore | None = None) -> asyncio.Task | None:
    """Start the reminder loop if it is not running (needs a running event loop)."""
    global _task, _announce
    if announce_fn is not None:
        _announce = announce_fn
    if _task is not None and not _task.done():
        return _task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    _task = loop.create_task(_loop(store or ReminderStore()), name="incanta-reminders")
    return _task


def stop() -> None:
    global _task
    if _task is not None:
        _task.cancel()
        _task = None


# ---------------------------------------------------------------------------
# High-level API used by tools
# ---------------------------------------------------------------------------


def add_timer(duration: str, label: str = "") -> tuple[Reminder, float]:
    seconds = parse_duration(duration)
    due = datetime.now().timestamp() + seconds
    r = ReminderStore().add(label or "timer", datetime.fromtimestamp(due), kind="timer")
    ensure_running()
    return r, seconds


def add_reminder(text: str, when: str) -> Reminder:
    dt = parse_when(when)
    r = ReminderStore().add(text, dt, kind="reminder")
    ensure_running()
    return r


def list_all() -> list[Reminder]:
    return ReminderStore().load()


def to_dict(r: Reminder) -> dict[str, Any]:
    d = asdict(r)
    d["due_iso"] = r.due_dt.isoformat(timespec="seconds")
    return d
