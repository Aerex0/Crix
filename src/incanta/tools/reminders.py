"""Timers, reminders and background watches."""

from __future__ import annotations

from incanta.core.tools import Risk, ToolContext, tool
from incanta.watchers import reminders as rem
from incanta.watchers import system as watch
from incanta.watchers.timeparse import humanize_delta, humanize_time


@tool(risk=Risk.SAFE, category="reminders")
async def set_timer(ctx: ToolContext, duration: str, label: str = "") -> str:
    """Start a countdown timer. Survives restarts.

    Args:
        duration: Natural length, e.g. "5 minutes", "1h30m", "90 seconds", "half an hour".
        label: Optional name, e.g. "pasta".
    """
    r, seconds = rem.add_timer(duration, label)
    name = f"{label} timer" if label else "Timer"
    return f"{name} set for {humanize_delta(seconds)}."


@tool(risk=Risk.SAFE, category="reminders")
async def set_reminder(ctx: ToolContext, text: str, when: str) -> str:
    """Remind the user about something at a time. Survives restarts.

    Args:
        text: What to remind about, e.g. "call mom".
        when: Natural time: "in 20 minutes", "at 5pm", "tomorrow at 9", "friday 3pm", "tonight".
    """
    r = rem.add_reminder(text, when)
    return f"Okay, I'll remind you to {r.text} {humanize_time(r.due_dt)}."


@tool(risk=Risk.SAFE, category="reminders")
async def list_reminders(ctx: ToolContext) -> str:
    """List pending timers, reminders and active watches."""
    items = rem.list_all()
    lines = [r.describe() for r in items]
    lines += [f"[{w.id}] watching: {w.description}" for w in watch.WATCHES.values()]
    if not lines:
        return "No timers, reminders or watches."
    return "\n".join(lines)


@tool(risk=Risk.LOW, category="reminders")
async def cancel_reminder(ctx: ToolContext, which: str) -> str:
    """Cancel a timer, reminder or watch.

    Args:
        which: Its id (from list_reminders), words from its text, "timer", or "all".
    """
    removed = rem.ReminderStore().remove(which)
    watches = watch.cancel_watch(which)
    if not removed and not watches:
        return f"Nothing matches '{which}'."
    names = [r.text for r in removed] + [w.description for w in watches]
    return "Cancelled: " + ", ".join(names) + "."


@tool(risk=Risk.SAFE, category="reminders")
async def notify_when_process_exits(ctx: ToolContext, name_or_pid: str) -> str:
    """Tell the user when a program or command finishes (a build, a download, an install).

    Args:
        name_or_pid: Process name (e.g. "cargo", "pacman"), part of its command line, or a PID.
    """
    w = watch.watch_process(name_or_pid)
    return f"Okay, I'll tell you when {w.description.removeprefix('process ').removesuffix(' exits')} finishes."


@tool(risk=Risk.SAFE, category="reminders")
async def notify_when_download_completes(ctx: ToolContext, folder: str = "~/Downloads") -> str:
    """Tell the user when the download in progress finishes.

    Args:
        folder: Folder the browser downloads into.
    """
    watch.watch_downloads(folder)
    return f"Watching {folder}; I'll tell you when the download is done."


@tool(risk=Risk.SAFE, category="reminders")
async def battery_watch(ctx: ToolContext, threshold: int = 20) -> str:
    """Warn the user when the battery drops below a percentage.

    Args:
        threshold: Percentage, e.g. 20.
    """
    watch.watch_battery(threshold)
    return f"I'll warn you when the battery drops below {threshold}%."
