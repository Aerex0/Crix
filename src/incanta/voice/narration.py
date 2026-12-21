"""Spoken progress while Incanta works: "Opening Settings… Clicking Wi-Fi…".

Silence during a multi-step task feels like a hang. ``Narrator`` turns tool
and line events into short spoken lines, but only when they help:

* nothing in the first ``after_s`` of a turn (a fast-path command finishes
  before narration would even start, and its own reply says what happened);
* at most one line per ``min_gap_s`` and ``max_per_turn`` lines per turn;
* never over speech already playing (the line is skipped, not queued: stale
  progress is worse than none);
* only tools with a phrase; reading and listing tools stay quiet unless the
  turn has been running long, when a generic "Still working" is allowed once.

Config:
    voice.narration.enabled      = true
    voice.narration.after_s      = 1.0
    voice.narration.min_gap_s    = 3.0
    voice.narration.max_per_turn = 4
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

_PHRASES: dict[str, str] = {
    "open_app": "Opening {name}",
    "open_url": "Opening the page",
    "open_file": "Opening the file",
    "click_element": "Clicking {description}",
    "click_mark": "Clicking",
    "click_at": "Clicking",
    "type_into": "Typing",
    "type_text": "Typing",
    "web_search": "Searching the web",
    "search_web": "Searching the web",
    "browse_web": "Browsing",
    "look_at_screen": "Looking at the screen",
    "read_screen": "Reading the screen",
    "show_marks": "Looking at the window",
    "run_command": "Running that",
    "find_files": "Looking for files",
    "search_files": "Looking for files",
    "focus_window": "Switching windows",
    "move_window": "Moving the window",
    "send_email": "Sending",
}
# Line verbs (``line_dispatched`` events) map to the same voice.
_VERBS: dict[str, str] = {
    "open": "Opening {target}",
    "click": "Clicking {target}",
    "press": "Clicking {target}",
    "type": "Typing",
    "scroll": "Scrolling",
    "focus": "Switching to {target}",
    "search": "Searching",
    "wait": "",
}
_SLOW_GENERIC = "Still working on it"


def _short(value: Any, limit: int = 28) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip().strip("\"'")
    if not text or ("/" in text and text.split("/")[0].isdigit()):
        return ""  # an element id is not something to say aloud
    return text if len(text) <= limit else text[: limit - 1].rsplit(" ", 1)[0]


def phrase_for(kind: str, data: dict[str, Any]) -> str | None:
    """The spoken line for one event, or None to stay quiet."""
    if kind == "tool_call":
        template = _PHRASES.get(str(data.get("name", "")))
        args = data.get("args") or {}
    elif kind == "line_dispatched":
        verb = str(data.get("verb", "")).lower()
        template = _VERBS.get(verb)
        raw = data.get("args")
        target = data.get("target")
        if not target and isinstance(raw, (list, tuple)) and raw:
            target = raw[0]
        elif not target and isinstance(raw, dict):
            target = raw.get("target") or raw.get("name")
        args = {"target": target}
    else:
        return None
    if not template:
        return None
    try:
        keys = re.findall(r"{(\w+)}", template)
        values = {k: _short(args.get(k)) if isinstance(args, dict) else "" for k in keys}
    except Exception:  # noqa: BLE001
        values = {}
    if any(not v for v in values.values()):
        template = re.sub(r"\s*{\w+}", "", template)
        values = {}
    return template.format(**values).strip() or None


@dataclass
class Narrator:
    speak: Callable[[str], None]
    busy: Callable[[], bool] = lambda: False
    enabled: bool = True
    after_s: float = 1.0
    min_gap_s: float = 3.0
    max_per_turn: int = 4
    slow_s: float = 8.0
    clock: Callable[[], float] = time.monotonic
    said: list[str] = field(default_factory=list)
    _turn_start: float | None = None
    _last: float = -1e9
    _count: int = 0
    _generic_done: bool = False

    def start_turn(self) -> None:
        self._turn_start, self._count, self._generic_done = self.clock(), 0, False

    def end_turn(self) -> None:
        self._turn_start = None

    def on_event(self, ev: Any) -> None:
        if not self.enabled or self._turn_start is None:
            return
        now = self.clock()
        elapsed = now - self._turn_start
        if elapsed < self.after_s or now - self._last < self.min_gap_s or self._count >= self.max_per_turn:
            return
        line = phrase_for(ev.kind, ev.data)
        if line is None and ev.kind == "tool_call" and elapsed >= self.slow_s and not self._generic_done:
            line, self._generic_done = _SLOW_GENERIC, True
        if not line or self.busy():
            return
        self._last, self._count = now, self._count + 1
        self.said.append(line)
        self.speak(line)
