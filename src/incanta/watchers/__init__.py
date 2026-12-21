"""Proactive watchers: reminders/timers, process/download/battery watches and
the desktop-notification listener.

Runtimes call once at startup::

    from incanta.watchers import start_watchers
    handle = await start_watchers(announce)   # announce: async (text) -> None
    ...
    handle.stop()
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from incanta.config import get_config

log = logging.getLogger("incanta.watchers")


@dataclass
class WatcherHandle:
    tasks: list[asyncio.Task] = field(default_factory=list)

    def stop(self) -> None:
        from incanta.watchers import reminders

        for t in self.tasks:
            t.cancel()
        reminders.stop()


async def start_watchers(announce: Callable[[str], Awaitable[None]]) -> WatcherHandle:
    """Start every enabled background watcher. Safe to call more than once."""
    from incanta.watchers import notifications, reminders, system

    cfg = get_config()
    handle = WatcherHandle()
    task = reminders.ensure_running(announce)
    if task is not None:
        handle.tasks.append(task)

    if cfg.get("watchers.notifications.enabled", True):
        handle.tasks.append(asyncio.get_running_loop().create_task(
            notifications.listen(announce), name="incanta-notifications"))

    threshold = cfg.get("watchers.battery.threshold", 15)
    if cfg.get("watchers.battery.enabled", True) and threshold:
        try:
            w = system.watch_battery(int(threshold))
            if w.task:
                handle.tasks.append(w.task)
        except LookupError:
            pass  # desktop without a battery

    if cfg.get("watchers.downloads.enabled", False):
        try:
            w = system.watch_downloads(cfg.get("watchers.downloads.dir", "~/Downloads"), timeout=10 ** 9, continuous=True)
            if w.task:
                handle.tasks.append(w.task)
        except LookupError:
            pass
    return handle


__all__ = ["start_watchers", "WatcherHandle"]
