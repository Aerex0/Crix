"""Acting modes: how much of the desktop Incanta may touch right now.

    background  acts through AT-SPI actions, EditableText and app/D-Bus APIs only.
                Your pointer and keyboard focus never move, so you keep working.
                Coordinate input (clicks, moves, drags) and injected keys are refused.
    drive       real pointer and keyboard. Needs a stop key (Esc twice) that is
                actually bound, and pauses the moment you touch the mouse or keys.
    guide       explains, points and draws on the overlay; never acts.
    dry_run     plans and shows every step on the overlay; posts nothing.

The mode lives in ``ctx.state["act_mode"]``; :func:`current_mode` falls back to
``ctx.dry_run`` and then to config ``modes.default``. Anything that acts asks
:func:`enforce` (pure, no I/O) or :func:`authorize` (adds the kill switch,
takeover pause and the optional "may I use your mouse for this?" escalation)
before posting input. Mode switches come from the ``set_act_mode`` tool, the
router fast path ("guide me", "drive mode", "dry run") or the UI, and every
switch emits an ``act_mode`` event so the overlay can show it.

Config (``[modes]``)::

    default  = "background"   # background | drive | guide | dry_run
    escalate = "ask"          # background -> drive for one turn: ask | auto | never
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from incanta.core.context import ToolContext

log = logging.getLogger("incanta.modes")

STATE_KEY = "act_mode"
# Turn id for which background mode was escalated to drive ("yes, use my mouse").
ESCALATED_KEY = "act_mode_escalated_turn"


class ActMode(str, Enum):
    BACKGROUND = "background"
    DRIVE = "drive"
    GUIDE = "guide"
    DRY_RUN = "dry_run"

    @classmethod
    def parse(cls, value: "str | ActMode | None") -> "ActMode | None":
        """Lenient parse: "Dry run", "dry-run", "dryrun", "Drive" all work."""
        if isinstance(value, ActMode):
            return value
        if not value:
            return None
        key = re.sub(r"[\s\-]+", "_", str(value).strip().lower())
        key = {"dryrun": "dry_run", "preview": "dry_run", "bg": "background", "teach": "guide"}.get(key, key)
        try:
            return cls(key)
        except ValueError:
            return None


class ActionKind(str, Enum):
    """What an action does to the desktop, as far as modes care."""

    READ = "read"          # screenshots, element tables, queries: never changes anything
    POINT = "point"        # companion cursor flies somewhere / labels a target
    DRAW = "draw"          # guide ink: circle, arrow, highlight, clear
    ELEMENT = "element"    # AT-SPI action on an element (press, set text, focus)
    API = "api"            # app or system API: D-Bus, shell, volume, window manager
    POINTER = "pointer"    # coordinate input: click, move, drag, scroll at x,y
    KEYS = "keys"          # injected key presses or typed text into the focused app


ACTING = frozenset({ActionKind.ELEMENT, ActionKind.API, ActionKind.POINTER, ActionKind.KEYS})
SHOWING = frozenset({ActionKind.READ, ActionKind.POINT, ActionKind.DRAW})

_ALLOWED: dict[ActMode, frozenset[ActionKind]] = {
    ActMode.BACKGROUND: SHOWING | {ActionKind.ELEMENT, ActionKind.API},
    ActMode.DRIVE: SHOWING | ACTING,
    ActMode.GUIDE: SHOWING,
    ActMode.DRY_RUN: SHOWING,
}

_REASONS: dict[ActMode, str] = {
    ActMode.BACKGROUND: (
        "background mode acts on elements only (press, type into, focus by element id) "
        "so the user's pointer never moves; coordinate clicks and key presses need drive mode"
    ),
    ActMode.GUIDE: "guide mode never acts: point at it or draw on it and tell the user what to do",
    ActMode.DRY_RUN: "dry run: show the step on the overlay instead of doing it",
}


@dataclass(frozen=True)
class ModeVerdict:
    """Answer of :func:`enforce`. Truthy when the action may run."""

    allowed: bool
    reason: str = ""
    mode: ActMode = ActMode.DRIVE
    # Dry-run refusals are not errors: the caller should show the step instead.
    simulate: bool = False
    # The mode that would allow it (background -> drive), so the caller can offer to switch.
    escalate: ActMode | None = None

    def __bool__(self) -> bool:
        return self.allowed


def enforce(mode: ActMode | str, action_kind: ActionKind | str) -> ModeVerdict:
    """May an action of ``action_kind`` run in ``mode``? Pure; never touches I/O.

    Unknown kinds count as acting (fail closed); an unknown mode counts as guide.
    """
    m = ActMode.parse(mode) or ActMode.GUIDE
    try:
        kind = ActionKind(action_kind)
    except ValueError:
        kind = ActionKind.POINTER
    if kind in _ALLOWED[m]:
        return ModeVerdict(True, mode=m)
    escalate = ActMode.DRIVE if m is ActMode.BACKGROUND and kind in (ActionKind.POINTER, ActionKind.KEYS) else None
    return ModeVerdict(False, _REASONS[m], mode=m, simulate=m is ActMode.DRY_RUN, escalate=escalate)


# ---------------------------------------------------------------------------
# Tool classification
# ---------------------------------------------------------------------------

# Tools whose kind can't be read from their category and risk alone.
TOOL_KINDS: dict[str, ActionKind] = {
    "click_at": ActionKind.POINTER,
    "move_mouse": ActionKind.POINTER,
    "drag": ActionKind.POINTER,
    "scroll": ActionKind.POINTER,
    "click_mark": ActionKind.POINTER,
    "type_text": ActionKind.KEYS,
    "press_keys": ActionKind.KEYS,
    "paste_text": ActionKind.KEYS,
    "play_macro": ActionKind.API,  # each replayed step goes through REGISTRY.call and is checked there
    "click_element": ActionKind.ELEMENT,
    "type_into": ActionKind.ELEMENT,
    "act_element": ActionKind.ELEMENT,
    "point_at": ActionKind.POINT,
    "draw": ActionKind.DRAW,
    "set_act_mode": ActionKind.READ,
}


def classify_tool(name: str, category: str = "", risk: int = 1) -> ActionKind:
    """Map a registered tool to an :class:`ActionKind`."""
    if name in TOOL_KINDS:
        return TOOL_KINDS[name]
    if int(risk) <= 0:
        return ActionKind.READ
    if category == "input":
        return ActionKind.POINTER
    return ActionKind.API


def enforce_tool(mode: ActMode | str, name: str, category: str = "", risk: int = 1) -> ModeVerdict:
    """:func:`enforce` for a tool call (what ``REGISTRY.call`` would ask)."""
    return enforce(mode, classify_tool(name, category, risk))


# ---------------------------------------------------------------------------
# Session state
# ---------------------------------------------------------------------------


def _cfg(key: str, default: Any) -> Any:
    try:
        from incanta.config import get_config

        return get_config().get(key, default)
    except Exception:  # noqa: BLE001
        return default


def default_mode() -> ActMode:
    return ActMode.parse(str(_cfg("modes.default", "background"))) or ActMode.BACKGROUND


def current_mode(ctx: "ToolContext | None") -> ActMode:
    """The session's acting mode: explicit switch, else ``ctx.dry_run``, else config."""
    if ctx is not None:
        explicit = ActMode.parse(ctx.state.get(STATE_KEY))
        if explicit is not None:
            return explicit
        if getattr(ctx, "dry_run", False):
            return ActMode.DRY_RUN
    return default_mode()


# Who can tell whether a stop key is bound. The kill switch installs itself here,
# so this module never imports input code.
StopKeyProbe = Callable[[], "tuple[bool, str]"]
_stop_key_probe: StopKeyProbe | None = None


def set_stop_key_probe(probe: StopKeyProbe | None) -> None:
    """Install ``probe() -> (bound, how_or_why)``; drive mode is refused while it says False."""
    global _stop_key_probe
    _stop_key_probe = probe


def stop_key_status() -> tuple[bool, str]:
    if _stop_key_probe is None:
        try:
            from incanta.core import killswitch  # noqa: F401  (installs the probe on import)
        except Exception as exc:  # noqa: BLE001
            return False, f"kill switch unavailable: {exc}"
    if _stop_key_probe is None:
        return False, "no kill switch"
    try:
        return _stop_key_probe()
    except Exception as exc:  # noqa: BLE001
        return False, f"stop key check failed: {exc}"


def _stop_key_required() -> bool:
    return bool(_cfg("killswitch.required", True))


def set_mode(ctx: "ToolContext", mode: ActMode | str) -> ModeVerdict:
    """Switch the session's mode. Drive is refused when no stop key could be bound."""
    m = ActMode.parse(mode)
    if m is None:
        return ModeVerdict(False, f"unknown mode {mode!r}; use background, drive, guide or dry_run", current_mode(ctx))
    if m is ActMode.DRIVE and _stop_key_required():
        bound, how = stop_key_status()
        if not bound:
            return ModeVerdict(
                False,
                f"drive mode needs a working stop key and none could be bound ({how}); "
                "staying in " + current_mode(ctx).value,
                current_mode(ctx),
            )
    previous = current_mode(ctx)
    ctx.state[STATE_KEY] = m.value
    ctx.state.pop(ESCALATED_KEY, None)
    ctx.emit("act_mode", mode=m.value, previous=previous.value)
    return ModeVerdict(True, mode=m)


async def authorize(ctx: "ToolContext", action_kind: ActionKind | str, *, turn_id: str | None = None,
                    what: str = "") -> ModeVerdict:
    """Everything an acting call must pass, in order:

    1. the kill switch has not fired and the user has not taken over;
    2. the mode allows the action;
    3. background refusing pointer/keys may escalate to drive for this turn
       (``modes.escalate``: ask the user once per turn, do it, or never).
    """
    try:
        kind = ActionKind(action_kind)
    except ValueError:
        kind = ActionKind.POINTER
    if kind in ACTING:
        blocked = _blocked_by_stop()
        if blocked:
            return ModeVerdict(False, blocked, current_mode(ctx))
    mode = current_mode(ctx)
    verdict = enforce(mode, kind)
    if verdict or verdict.escalate is None:
        if verdict and mode is ActMode.DRIVE and kind in (ActionKind.POINTER, ActionKind.KEYS) and _stop_key_required():
            bound, how = stop_key_status()
            if not bound:
                return ModeVerdict(False, f"drive mode is suspended: no stop key is bound ({how})", mode)
        return verdict
    turn = turn_id or str(ctx.state.get("turn_id", ""))
    if ctx.state.get(ESCALATED_KEY) == turn and turn:
        return ModeVerdict(True, mode=ActMode.DRIVE)
    policy = str(_cfg("modes.escalate", "ask")).lower()
    if policy == "never":
        return verdict
    bound, how = stop_key_status()
    if _stop_key_required() and not bound:
        return ModeVerdict(False, verdict.reason + f"; drive is unavailable too ({how})", mode)
    if policy != "auto":
        prompt = f"Use your mouse and keyboard for this step{': ' + what if what else ''}? Esc twice stops me."
        if not await ctx.confirm(prompt, 1):
            return ModeVerdict(False, "the user kept background mode: " + verdict.reason, mode)
    if turn:
        ctx.state[ESCALATED_KEY] = turn
    ctx.emit("act_mode", mode=ActMode.DRIVE.value, previous=mode.value, escalated=True)
    return ModeVerdict(True, mode=ActMode.DRIVE)


def _blocked_by_stop() -> str:
    """Why acting is blocked right now by the kill switch or a takeover, or ""."""
    try:
        from incanta.core.killswitch import blocked_reason
    except Exception:  # noqa: BLE001
        return ""
    return blocked_reason()


# ---------------------------------------------------------------------------
# Voice phrases
# ---------------------------------------------------------------------------

_PHRASES: list[tuple[re.Pattern[str], ActMode]] = [
    (re.compile(p), mode)
    for mode, pats in (
        (ActMode.GUIDE, (
            r"guide me", r"(?:switch to |go to |use |enter )?guide mode", r"(?:just )?show me how",
            r"teach me", r"don'?t (?:touch|click) anything(?:,? just show me)?",
        )),
        (ActMode.DRIVE, (
            r"(?:switch to |go to |use |enter )?drive mode", r"take (?:the )?(?:wheel|control|over)",
            r"you drive", r"use (?:my|the) mouse(?: and keyboard)?", r"drive",
        )),
        (ActMode.DRY_RUN, (
            r"(?:switch to |go to |use |enter |do a )?dry[\s-]?run(?: mode)?", r"(?:just )?pretend",
            r"simulate(?: it)?", r"preview mode",
        )),
        (ActMode.BACKGROUND, (
            r"(?:switch to |go to |use |enter |back to )?background mode", r"work in the background",
            r"(?:stay|keep) out of my way", r"(?:hands off|don'?t use) (?:my|the) (?:mouse|cursor|pointer)",
            r"give me (?:back )?my mouse", r"normal mode",
        )),
    )
    for p in pats
]

_FILLER = re.compile(r"^(?:(?:hey|ok|okay)\s+)?(?:incanta[\s,]*)?(?:(?:please|can you|could you)\s+)*|[\s.!?,]+$")


def parse_mode_phrase(text: str) -> ActMode | None:
    """Whole-utterance match for a mode switch ("guide me", "drive mode", "dry run")."""
    t = _FILLER.sub("", " ".join((text or "").lower().split()))
    t = re.sub(r"\s+(?:please|now|mode on)$", "", t).strip()
    for pattern, mode in _PHRASES:
        if pattern.fullmatch(t):
            return mode
    return None


_CONFIRM = {
    ActMode.BACKGROUND: "Background mode: I'll work through the apps themselves and leave your mouse alone.",
    ActMode.DRIVE: "Drive mode: I'll use the mouse and keyboard. Touch them to pause me, press Esc twice to stop.",
    ActMode.GUIDE: "Guide mode: I'll point and draw, and you do the clicking.",
    ActMode.DRY_RUN: "Dry run: I'll show each step and do nothing.",
}


def describe(mode: ActMode) -> str:
    return _CONFIRM[mode]


# ---------------------------------------------------------------------------
# Tool + router fast path
# ---------------------------------------------------------------------------


def _register() -> None:
    from incanta.core.tools import Risk, ToolResult, tool

    @tool(risk=Risk.SAFE, category="modes", name="set_act_mode")  # spoken switches hit the router first
    async def set_act_mode(ctx: "ToolContext", mode: str) -> ToolResult:
        """Switch how Incanta acts: background (through apps, your mouse stays yours), drive (real mouse and keyboard), guide (point and draw, never click) or dry_run (show steps, do nothing).

        Args:
            mode: background | drive | guide | dry_run
        """
        verdict = set_mode(ctx, mode)
        if not verdict:
            return ToolResult(ok=False, output=verdict.reason)
        return ToolResult(ok=True, output=describe(verdict.mode), data={"mode": verdict.mode.value})

    try:
        from incanta.brain import router
    except Exception:  # noqa: BLE001
        return
    rule = getattr(router, "rule", None)
    hit_cls = getattr(router, "RouterHit", None)
    if rule is None or hit_cls is None:
        return

    for pattern, mode in _PHRASES:

        def build(_m: re.Match[str], _mode: ActMode = mode) -> Any:
            return hit_cls(tool="set_act_mode", args={"mode": _mode.value})

        try:
            rule(pattern.pattern)(build)
        except Exception:  # noqa: BLE001
            log.debug("router rule for %s not registered", mode, exc_info=True)


try:
    _register()
except Exception:  # noqa: BLE001  (a broken registry must not break mode checks)
    log.debug("set_act_mode tool not registered", exc_info=True)
