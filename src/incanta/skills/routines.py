"""Routines: run a prompt on a schedule ("every weekday at 9:00: morning briefing").

Persisted in ``<data_dir>/routines.yaml``. The runtime supplies the callback
that actually runs a prompt through the agent::

    from incanta.skills.routines import start_routines
    task = start_routines(run_prompt)      # run_prompt: async (prompt: str) -> None

Schedules are parsed deterministically (see ``schedule.py``); with
``skills.routines_llm_fallback = true`` an unparseable phrase is converted to a
cron expression by the fast LLM.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable

import yaml

from incanta.config import get_config
from incanta.core.events import BUS
from incanta.skills.schedule import Schedule, parse_schedule

log = logging.getLogger("incanta.routines")

RunPrompt = Callable[[str], Awaitable[object]]


@dataclass
class Routine:
    id: str
    name: str
    schedule: str
    prompt: str
    enabled: bool = True
    last_run: float = 0.0
    next_run: float = 0.0

    def parsed(self) -> Schedule:
        return parse_schedule(self.schedule)


def routines_path() -> Path:
    return get_config().data_dir / "routines.yaml"


def load() -> list[Routine]:
    try:
        data = yaml.safe_load(routines_path().read_text(encoding="utf-8")) or []
    except FileNotFoundError:
        return []
    out = []
    for d in data if isinstance(data, list) else []:
        try:
            out.append(Routine(**{k: d[k] for k in d if k in Routine.__dataclass_fields__}))
        except TypeError:
            continue
    return out


def save(items: list[Routine]) -> None:
    p = routines_path()
    p.write_text(yaml.safe_dump([r.__dict__ for r in items], sort_keys=False, allow_unicode=True), encoding="utf-8")


async def _llm_cron(text: str) -> str | None:
    if not get_config().get("skills.routines_llm_fallback", False):
        return None
    from incanta.brain.llm import get_llm

    out = await get_llm("fast").complete(
        f"Convert this schedule to a 5-field cron expression. Reply with the cron expression only.\nSchedule: {text}",
        temperature=0,
    )
    m = re.search(r"([\d*/,\-]+\s+){4}[\d*/,\-]+", out)
    return m.group(0) if m else None


async def add(name: str, schedule: str, prompt: str) -> Routine:
    try:
        sched = parse_schedule(schedule)
    except ValueError:
        cron = await _llm_cron(schedule)
        if not cron:
            raise
        schedule, sched = cron, parse_schedule(cron)
    nxt = sched.next_run(datetime.now())
    r = Routine(id=secrets.token_hex(2), name=name.strip() or prompt[:30], schedule=schedule, prompt=prompt.strip(),
                next_run=nxt.timestamp() if nxt else 0.0)
    items = [x for x in load() if x.name.lower() != r.name.lower()]
    items.append(r)
    save(items)
    _wake()
    return r


def remove(query: str) -> list[Routine]:
    q = query.strip().lower()
    items = load()
    hit = [r for r in items if q in {"all", r.id, r.name.lower()}] or [r for r in items if q and q in r.name.lower()]
    if hit:
        save([r for r in items if r not in hit])
        _wake()
    return hit


def describe(r: Routine) -> str:
    try:
        when = r.parsed().describe()
    except ValueError:
        when = r.schedule
    nxt = f", next {datetime.fromtimestamp(r.next_run):%a %H:%M}" if r.next_run else ""
    state = "" if r.enabled else " (paused)"
    return f"[{r.id}] {r.name}: {when}{nxt}{state} -> \"{r.prompt}\""


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------

_wake_event: asyncio.Event | None = None


def _wake() -> None:
    if _wake_event is not None:
        _wake_event.set()


def due(now: datetime, items: list[Routine]) -> tuple[list[Routine], list[Routine]]:
    """Return (routines to run now, updated list). Pure: easy to test."""
    ts = now.timestamp()
    to_run = []
    for r in items:
        try:
            sched = r.parsed()
        except ValueError:
            continue
        if not r.next_run:
            nxt = sched.next_run(now)
            r.next_run = nxt.timestamp() if nxt else 0.0
            continue
        if r.enabled and r.next_run <= ts:
            # missed by more than an hour (machine was off): skip to the next slot
            if ts - r.next_run <= float(get_config().get("skills.routine_grace", 3600)):
                to_run.append(r)
            r.last_run = ts
            nxt = sched.next_run(now)
            r.next_run = nxt.timestamp() if nxt else 0.0
            if sched.kind == "once":
                r.enabled = False
    return to_run, items


async def _loop(run_prompt: RunPrompt) -> None:
    global _wake_event
    _wake_event = asyncio.Event()
    while True:
        items = load()
        to_run, items = due(datetime.now(), items)
        save(items) if items else None
        for r in to_run:
            BUS.emit("notify", title="Routine", body=f"Running {r.name}", urgency=0, source="routine")
            try:
                await run_prompt(r.prompt)
            except Exception:  # noqa: BLE001
                log.exception("routine %s failed", r.name)
        upcoming = [r.next_run for r in items if r.enabled and r.next_run]
        delay = min(60.0, max(1.0, min(upcoming) - datetime.now().timestamp())) if upcoming else 60.0
        _wake_event.clear()
        try:
            await asyncio.wait_for(_wake_event.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass


def start_routines(run_prompt: RunPrompt) -> asyncio.Task:
    """Start the routine scheduler (call from a running event loop)."""
    return asyncio.get_running_loop().create_task(_loop(run_prompt), name="incanta-routines")
