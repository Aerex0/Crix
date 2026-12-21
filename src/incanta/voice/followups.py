"""Short conversational follow-ups handled without the LLM.

People talk to a voice assistant the way they talk to a person at the
controls: "volume up" ... "a little more" ... "again" ... "too much". And when
it clicks the wrong "Save": "no, the other one". Each of those is a full agent
turn otherwise (seconds, and a model that may not remember what "more" refers
to); here they are a dictionary lookup on the recent event history.

``FollowupTracker`` listens to ``tool_call`` / ``tool_result`` events:

* adjustments (``change_volume``, ``change_brightness``, ``scroll``, media
  next/previous) are remembered as repeatable, and ``parse_adjust`` turns
  "again", "a little more", "a lot more", "less", "too much" into a scaled
  repeat (or reversal) of the last one;
* UI steps (``click_element``) are remembered with the target that was hit,
  so "no, the other one" can re-run the step on the next candidate. Any tool
  can also publish its own ranked candidates with a ``ui_candidates`` event
  ``{tool, args: [dict, ...], chosen: int}``; those are used first.

Everything is time-boxed: a "more" a minute later is not about the volume.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

log = logging.getLogger("incanta.voice.followups")

REPEAT_WINDOW_S = 45.0
OTHER_WINDOW_S = 90.0

# Tools whose effect can be repeated, scaled or reversed. value: the numeric
# argument to scale, the direction argument to flip (or None) and the minimum
# step after scaling.
_ADJUSTABLE: dict[str, tuple[str | None, str | None, int]] = {
    "change_volume": ("delta", None, 2),
    "change_brightness": ("delta", None, 2),
    "scroll": ("amount", "direction", 1),
    "media_control": (None, "action", 0),
}
_OPPOSITE = {"up": "down", "down": "up", "left": "right", "right": "left", "next": "previous", "previous": "next"}

_ADJUST_RE = re.compile(
    r"^\W*(?:(?:and|ok|okay|yeah|now)\W+)?"
    r"(?:(?P<again>again|once more|one more time|do (?:that|it) again|repeat that|same again|keep going|more of that)"
    r"|(?:(?P<size>a (?:little|tiny|bit|tad|touch)(?: bit)?|slightly|a lot|much|way|even|a few)\s+)?(?P<dir>more|less|further|louder|quieter|higher|lower|brighter|dimmer)"
    r"|(?P<undo>too much|too far|back (?:a bit|a little)|go back a bit|that'?s too (?:much|loud|bright|far)))"
    r"(?:\s+(?:please|again))?\W*$",
    re.I,
)
_OTHER_RE = re.compile(
    r"^\W*(?:no\W+|nope\W+|not that(?: one)?\W+|wrong one\W*)*"
    r"(?:(?:i meant |i said )?the other one|(?:the )?other one|not that one|wrong one|the next one|try the next one)\W*$",
    re.I,
)
_ABSOLUTE_DIR = {"louder": 1, "higher": 1, "brighter": 1, "quieter": -1, "lower": -1, "dimmer": -1}
_VOLUME = frozenset({"change_volume"})
_BRIGHTNESS = frozenset({"change_brightness"})
_DIR_TOOLS = {"louder": _VOLUME, "quieter": _VOLUME, "brighter": _BRIGHTNESS, "dimmer": _BRIGHTNESS,
              "higher": _VOLUME | _BRIGHTNESS, "lower": _VOLUME | _BRIGHTNESS}


@dataclass
class Adjust:
    """A parsed adjustment request: scale the last step, reverse it, or point it.

    "more"/"less" are relative to the last step; "louder"/"dimmer" name an
    absolute direction (``sign``), so "quieter" after "volume down" goes on down."""

    scale: float = 1.0
    reverse: bool = False
    sign: int = 0
    only: frozenset[str] | None = None  # "louder" is about volume, "dimmer" about brightness


def parse_adjust(text: str) -> Adjust | None:
    """ "again" → x1, "a little more" → x0.5, "a lot more" → x2, "less"/"too much" → reversed."""
    m = _ADJUST_RE.match(text.strip())
    if not m:
        return None
    if m.group("again"):
        return Adjust()
    if m.group("undo"):
        return Adjust(scale=0.5, reverse=True)
    size = (m.group("size") or "").lower()
    scale = 1.0
    if size.startswith(("a little", "a tiny", "a bit", "a tad", "a touch", "slightly")):
        scale = 0.5
    elif size in ("a lot", "much", "way"):
        scale = 2.0
    word = m.group("dir").lower()
    if word in _ABSOLUTE_DIR:
        return Adjust(scale=scale, sign=_ABSOLUTE_DIR[word], only=_DIR_TOOLS[word])
    return Adjust(scale=scale, reverse=word == "less")


def is_other_one(text: str) -> bool:
    return bool(_OTHER_RE.match(text.strip()))


@dataclass
class Step:
    tool: str
    args: dict[str, Any]
    at: float = field(default_factory=time.monotonic)
    # For UI steps: what was hit and what else could have been meant.
    tried: list[dict[str, Any]] = field(default_factory=list)
    candidates: list[dict[str, Any]] | None = None


Candidates = Callable[[Step, dict[str, Any]], Awaitable[list[dict[str, Any]]]]


def scaled_args(step: Step, adj: Adjust) -> dict[str, Any] | None:
    """Arguments that repeat ``step`` scaled/reversed by ``adj``; None if impossible."""
    spec = _ADJUSTABLE.get(step.tool)
    if spec is None or (adj.only is not None and step.tool not in adj.only):
        return None
    num_key, dir_key, minimum = spec
    args = dict(step.args)
    if num_key is not None:
        try:
            value = int(args.get(num_key, 0))
        except (TypeError, ValueError):
            return None
        if value == 0 and step.tool != "scroll":
            return None
        if step.tool == "scroll" and value == 0:
            value = 5
        size = max(minimum, int(abs(value) * adj.scale + 0.5))  # 2.5 → 3, not banker's 2
        sign = -1 if value < 0 else 1
        if adj.sign and dir_key is None:
            sign = adj.sign
        elif adj.reverse and dir_key is None:
            sign = -sign
        args[num_key] = sign * size
    if dir_key is not None:
        current = str(args.get(dir_key, "down" if step.tool == "scroll" else ""))
        if adj.sign:
            return None  # "louder" says nothing about scrolling or skipping tracks
        if adj.reverse:
            flipped = _OPPOSITE.get(current)
            if flipped is None:
                return None
            args[dir_key] = flipped
        elif current:
            args[dir_key] = current
    if step.tool == "media_control" and args.get("action") not in ("next", "previous"):
        return None
    return args


class FollowupTracker:
    """Keeps the last repeatable adjustment and the last UI step from bus events."""

    def __init__(self, candidates: Candidates | None = None) -> None:
        self.last_adjust: Step | None = None
        self.last_ui: Step | None = None
        self._pending: dict[str, dict[str, Any]] = {}
        self._candidates = candidates or default_candidates
        self.replaying = False  # our own re-runs must not reset the history

    # -- bus ------------------------------------------------------------------
    def on_event(self, ev: Any) -> None:
        kind, data = ev.kind, ev.data
        if kind == "tool_call":
            self._pending[str(data.get("name"))] = dict(data.get("args") or {})
        elif kind == "tool_result":
            name = str(data.get("name"))
            args = self._pending.pop(name, None)
            if args is None or not data.get("ok"):
                return
            if name in _ADJUSTABLE:
                self.last_adjust = Step(name, args)
            elif name == "click_element" and not self.replaying:
                self.last_ui = Step(name, args, tried=[dict(args)])
        elif kind == "ui_candidates":
            options = [dict(a) for a in data.get("args") or [] if isinstance(a, dict)]
            if not options:
                return
            chosen = int(data.get("chosen", 0) or 0)
            tried = [options[chosen]] if 0 <= chosen < len(options) else []
            self.last_ui = Step(str(data.get("tool")), tried[0] if tried else options[0], tried=tried, candidates=options)

    # -- queries --------------------------------------------------------------
    def repeat_for(self, text: str, now: float | None = None) -> tuple[str, dict[str, Any]] | None:
        """(tool, args) to run for "again"/"a little more"/... or None."""
        adj = parse_adjust(text)
        step = self.last_adjust
        if adj is None or step is None:
            return None
        if (now or time.monotonic()) - step.at > REPEAT_WINDOW_S:
            return None
        args = scaled_args(step, adj)
        return (step.tool, args) if args is not None else None

    async def other_for(self, text: str, ctx: dict[str, Any] | None = None,
                        now: float | None = None) -> tuple[str, dict[str, Any]] | None:
        """(tool, args) re-running the last UI step on the next candidate, or None."""
        if not is_other_one(text):
            return None
        step = self.last_ui
        if step is None or (now or time.monotonic()) - step.at > OTHER_WINDOW_S:
            return None
        options = step.candidates
        if options is None:
            try:
                options = await self._candidates(step, ctx or {})
            except Exception:  # noqa: BLE001
                log.debug("candidate lookup failed", exc_info=True)
                return None
            step.candidates = options
        for opt in options:
            if opt not in step.tried:
                step.tried.append(opt)
                step.at = time.monotonic()
                return step.tool, opt
        return None


async def default_candidates(step: Step, state: dict[str, Any]) -> list[dict[str, Any]]:
    """Other elements matching the last ``click_element`` description, best first.

    Uses a fresh accessibility snapshot of the focused window and drops the
    element that was hit (``ctx.state["last_target"]``), so the list is what
    the user could have meant instead. Empty when AT-SPI is unavailable."""
    if step.tool != "click_element":
        return []
    import asyncio

    from incanta.perception import atspi

    desc = str(step.args.get("description", ""))
    if not desc or "/" in desc:
        return []
    snap = await asyncio.to_thread(atspi.snapshot_full)
    if not getattr(snap, "ok", False):
        return []
    found = atspi.find(desc, role=step.args.get("role"), elements=snap.elements, limit=6)
    hit = state.get("last_target") or {}
    hit_xy = (hit.get("x"), hit.get("y"))
    out: list[dict[str, Any]] = []
    for el in found:
        x, y, w, h = el.bbox
        if hit_xy[0] is not None and x <= hit_xy[0] <= x + w and y <= hit_xy[1] <= y + h:
            continue  # the one we already clicked
        out.append({**step.args, "description": el.id})
    return out
