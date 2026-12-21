"""Listen to desktop notifications so Incanta can read the important ones aloud.

Runs ``dbus-monitor --session "interface='org.freedesktop.Notifications',member='Notify'"``
and parses the Notify(app_name, replaces_id, app_icon, summary, body, actions,
hints, timeout) calls. Matching notifications become ``notify`` BUS events
(``source="desktop"``) and, if ``watchers.notifications.speak`` is on, are
announced.

Config (``[watchers.notifications]``):
  enabled = true
  speak = true
  apps = ["Slack", "Thunderbird", "Signal"]   # always announce these apps
  ignore_apps = ["Spotify", "incanta"]            # never announce
  min_urgency = "critical"                     # low | normal | critical (for apps not in `apps`)
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
from typing import Any, Awaitable, Callable, Iterable, Iterator

from incanta.config import get_config
from incanta.core.events import BUS

log = logging.getLogger("incanta.notifications")

MATCH = "interface='org.freedesktop.Notifications',member='Notify'"
URGENCY = {"low": 0, "normal": 1, "critical": 2}
_STRING = re.compile(r'^\s*string "(.*)$', re.S)


def parse_dbus_monitor(lines: Iterable[str]) -> Iterator[dict[str, Any]]:
    """Parse dbus-monitor text output into notification dicts.

    Yields {"app", "summary", "body", "urgency" (0-2), "actions": [str]}.
    """
    current: dict[str, Any] | None = None
    strings: list[str] = []
    depth = 0
    pending: list[str] | None = None  # multi-line string accumulator
    last_hint_key: str | None = None
    hints: dict[str, Any] = {}
    actions: list[str] = []

    def finish() -> dict[str, Any] | None:
        if current is None or len(strings) < 4:
            return None
        return {
            "app": strings[0],
            "icon": strings[1],
            "summary": strings[2],
            "body": strings[3],
            "urgency": int(hints.get("urgency", 1)),
            "actions": actions[1::2] if len(actions) > 1 else [],
        }

    for raw in lines:
        line = raw.rstrip("\n")
        if pending is not None:
            pending.append(line)
            if line.endswith('"') and not line.endswith('\\"'):
                value = "\n".join(pending)[:-1]
                pending = None
                _store(value, depth, strings, actions, hints, last_hint_key)
                if depth >= 2 and last_hint_key is None:
                    last_hint_key = value
            continue
        if line.startswith(("method call", "signal", "method return", "error")):
            res = finish()
            if res:
                yield res
            current = {} if "member=Notify" in line else None
            strings, actions, hints, depth, last_hint_key = [], [], {}, 0, None
            continue
        if current is None:
            continue
        s = line.strip()
        if s.startswith("array ["):
            depth += 1
            continue
        if s.startswith("dict entry("):
            depth += 1
            last_hint_key = None
            continue
        if s in ("]", ")"):
            depth = max(0, depth - 1)
            continue
        m = _STRING.match(line)
        if m:
            body = m.group(1)
            if body.endswith('"') and not body.endswith('\\"'):
                value = body[:-1]
                _store(value, depth, strings, actions, hints, last_hint_key)
                if depth >= 2 and last_hint_key is None:
                    last_hint_key = value
            else:
                pending = [body]
            continue
        vm = re.match(r"^\s*variant\s+(?:byte|uint32|int32|boolean)\s+(\S+)", line)
        if vm and depth >= 2 and last_hint_key:
            val = vm.group(1)
            hints[last_hint_key] = int(val) if val.isdigit() else val
            continue
    res = finish()
    if res:
        yield res


def _store(value: str, depth: int, strings: list[str], actions: list[str], hints: dict, key: str | None) -> None:
    if depth == 0:
        strings.append(value)
    elif depth == 1:
        actions.append(value)
    elif depth >= 2 and key is not None:
        hints[key] = value


def is_important(n: dict[str, Any], cfg: Any = None) -> bool:
    cfg = cfg or get_config()
    app = (n.get("app") or "").lower()
    ignore = [a.lower() for a in cfg.get("watchers.notifications.ignore_apps", ["incanta", "notify-send"])]
    if app in ignore:
        return False
    allow = [a.lower() for a in cfg.get("watchers.notifications.apps", [])]
    if app and app in allow:
        return True
    floor = URGENCY.get(str(cfg.get("watchers.notifications.min_urgency", "critical")).lower(), 2)
    return int(n.get("urgency", 1)) >= floor


def spoken(n: dict[str, Any]) -> str:
    app = n.get("app") or "A notification"
    summary = re.sub(r"<[^>]+>", "", n.get("summary") or "").strip()
    body = re.sub(r"<[^>]+>", "", n.get("body") or "").strip()
    if len(body) > 160:
        body = body[:157] + "..."
    text = f"{app}: {summary}"
    return f"{text}. {body}" if body and body != summary else text


async def listen(announce: Callable[[str], Awaitable[None]] | None = None) -> None:
    """Run dbus-monitor until cancelled, emitting events for important notifications."""
    if not shutil.which("dbus-monitor"):
        log.info("dbus-monitor not found; notification listener disabled")
        return
    proc = await asyncio.create_subprocess_exec(
        "dbus-monitor", "--session", MATCH,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    speak = bool(get_config().get("watchers.notifications.speak", True))
    try:
        assert proc.stdout is not None
        block: list[str] = []
        while True:
            try:
                raw = await asyncio.wait_for(proc.stdout.readline(), timeout=0.4 if block else None)
            except asyncio.TimeoutError:
                # message complete (dbus-monitor writes a call in one burst)
                for n in parse_dbus_monitor(block):
                    await _handle(n, announce if speak else None)
                block = []
                continue
            if not raw:
                break
            line = raw.decode("utf-8", "replace")
            # each message starts at column 0; flush the previous block then
            if line.startswith(("method call", "signal", "method return", "error")) and block:
                for n in parse_dbus_monitor(block):
                    await _handle(n, announce if speak else None)
                block = []
            block.append(line)
    finally:
        if proc.returncode is None:
            proc.terminate()


async def _handle(n: dict[str, Any], announce: Callable[[str], Awaitable[None]] | None) -> None:
    if not is_important(n):
        return
    BUS.emit("notify", title=n["summary"], body=n["body"], urgency=n["urgency"], app=n["app"], source="desktop")
    if announce is not None:
        try:
            await announce(spoken(n))
        except Exception:  # noqa: BLE001
            log.exception("announce failed")
