"""Deterministic fast path: frequent commands run without an LLM call.

``match("volume to fifty")`` → ``RouterHit(tool="set_volume", args={"percent": 50})``.

The router is deliberately conservative. Every pattern is anchored to the
whole (normalised) utterance, so "what time is it in Tokyo" or "open the file
I downloaded yesterday" fall through to the agent. A hit is only returned when
the target tool is registered right now, and its arguments are trimmed to the
tool's real parameters.

Compound requests ("turn on bluetooth and play music") are split on "and",
"then" and commas; if *every* part is a fast-path hit on its own, the router
returns one ``run_steps`` hit that runs them in order, still without a model
call. One part that doesn't match sends the whole request to the agent.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable

from incanta.core.tools import REGISTRY, Risk, ToolRegistry, ToolResult, ToolSpec


@dataclass
class RouterHit:
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    reply: str = ""
    # True for "stop" / "cancel": the caller should interrupt, not call a tool.
    interrupt: bool = False


INTERRUPT = "__interrupt__"

# ---------------------------------------------------------------------------
# Normalisation and numbers
# ---------------------------------------------------------------------------

_PREFIX = re.compile(
    r"^(?:(?:hey|hi|ok|okay|yo)\s+)?(?:incanta|cricks|chris|kricks)?[\s,]*"
    r"(?:(?:please|can you|could you|would you|will you|kindly)\s+)*",
)
_SUFFIX = re.compile(r"(?:\s+(?:please|for me|now|right now|thanks|thank you))+$")

_UNITS = {
    "zero": 0, "oh": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fourty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
_ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10}
_NUMWORD = "|".join(sorted([*_UNITS, *_TENS, *_ORDINALS, "hundred", "a", "and"], key=len, reverse=True))
NUM = rf"(?:\d{{1,3}}|(?:(?:{_NUMWORD})[\s-]*)+)"


def words_to_int(text: str) -> int | None:
    """Parse "50", "fifty", "fifty-five", "a hundred", "one hundred and ten", "third"."""
    text = text.strip().lower()
    if text.isdigit():
        return int(text)
    total, current, seen = 0, 0, False
    for word in re.split(r"[\s-]+", text):
        if not word or word == "and":
            continue
        if word in _UNITS:
            current += _UNITS[word]
        elif word in _TENS:
            current += _TENS[word]
        elif word in _ORDINALS:
            current += _ORDINALS[word]
        elif word == "hundred":
            current = (current or 1) * 100
        elif word == "a":
            current += 0
            continue
        else:
            return None
        seen = True
    return total + current if seen else None


def normalise(text: str) -> str:
    t = text.lower().strip()
    t = re.sub(r"[“”\"!?.,;:]+$", "", t)
    t = re.sub(r"^[\s,.!?]+", "", t)
    t = re.sub(r"\s+", " ", t)
    t = t.replace("per cent", "percent").replace("%", " percent")
    t = _PREFIX.sub("", t, count=1).strip()
    t = _SUFFIX.sub("", t).strip(" ,.!?")
    return re.sub(r"\s+", " ", t)


# ---------------------------------------------------------------------------
# Intent table
# ---------------------------------------------------------------------------

Builder = Callable[[re.Match[str]], RouterHit | None]
_RULES: list[tuple[re.Pattern[str], Builder]] = []


def rule(*patterns: str) -> Callable[[Builder], Builder]:
    def deco(fn: Builder) -> Builder:
        for p in patterns:
            _RULES.append((re.compile(rf"^(?:{p})$"), fn))
        return fn

    return deco


_PCT = rf"(?P<n>{NUM})\s*(?:percent)?"
_THE = r"(?:the\s+)?"
_STEP = 10


def _num(m: re.Match[str], group: str = "n") -> int | None:
    raw = m.groupdict().get(group)
    return words_to_int(raw) if raw else None


@rule(r"stop|cancel|abort|never ?mind|shut up|be quiet|quiet|stop (?:it|that|talking|everything)|cancel (?:it|that)")
def _stop(m: re.Match[str]) -> RouterHit:
    return RouterHit(INTERRUPT, reply="Okay.", interrupt=True)


# Volume ---------------------------------------------------------------------
@rule(
    rf"(?:set|change|put|turn) {_THE}volume (?:to|at) {_PCT}",
    rf"{_THE}volume (?:to |at )?{_PCT}",
    rf"(?:set|turn) {_THE}volume {_PCT}",
)
def _set_volume(m: re.Match[str]) -> RouterHit | None:
    n = _num(m)
    if n is None or not 0 <= n <= 150:
        return None
    return RouterHit("set_volume", {"percent": n}, f"Volume {n}%.")


@rule(
    rf"(?:turn |crank )?{_THE}volume (?P<dir>up|down)(?: by {_PCT})?",
    rf"(?:turn|crank) (?P<dir>up|down) {_THE}volume(?: by {_PCT})?",
    rf"(?P<dir>increase|decrease|raise|lower|reduce) {_THE}volume(?: by {_PCT})?",
    r"(?P<dir>louder|quieter|softer)",
    r"make it (?P<dir>louder|quieter|softer)",
)
def _change_volume(m: re.Match[str]) -> RouterHit | None:
    step = _num(m) if m.groupdict().get("n") else _STEP
    if step is None or not 0 < step <= 100:
        return None
    down = m.group("dir") in {"down", "decrease", "lower", "reduce", "quieter", "softer"}
    delta = -step if down else step
    return RouterHit("change_volume", {"delta": delta}, "Turning it down." if down else "Turning it up.")


@rule(r"mute|mute (?:the )?(?:volume|sound|audio|speakers?)|(?P<un>unmute)(?: (?:the )?(?:volume|sound|audio|speakers?))?")
def _mute(m: re.Match[str]) -> RouterHit:
    unmute = bool(m.groupdict().get("un"))
    return RouterHit("mute", {"__mute__": not unmute}, "Unmuted." if unmute else "Muted.")


# Media ----------------------------------------------------------------------
_MEDIA = r"(?: (?:the )?(?:music|song|track|video|playback|media|spotify))?"


@rule(
    rf"(?P<a>play|resume|continue){_MEDIA}",
    rf"(?P<a>pause|stop the music|stop playback|stop the song|stop the video){_MEDIA}",
    rf"(?P<a>next|skip)(?: (?:this )?(?:song|track|one|video))?",
    rf"(?P<a>previous|last|go back a)(?: (?:song|track|video))",
    r"(?P<a>previous)",
    rf"(?P<a>play pause|play/pause|toggle){_MEDIA}",
)
def _media(m: re.Match[str]) -> RouterHit:
    word = m.group("a")
    action = {
        "play": "play", "resume": "play", "continue": "play",
        "next": "next", "skip": "next",
        "previous": "previous", "last": "previous", "go back a": "previous",
        "play pause": "toggle", "play/pause": "toggle", "toggle": "toggle",
    }.get(word, "pause")
    return RouterHit("media_control", {"action": action}, {"play": "Playing.", "pause": "Paused.", "next": "Next.", "previous": "Previous.", "toggle": "Done."}[action])


# Workspaces -----------------------------------------------------------------
@rule(
    rf"(?:go to|switch to|move to|open|show) (?:the )?(?:workspace|desktop) (?:number )?(?P<n>{NUM})",
    rf"(?:workspace|desktop) (?:number )?(?P<n>{NUM})",
    rf"(?:go to|switch to) (?:the )?(?P<n>{NUM}) (?:workspace|desktop)",
)
def _workspace(m: re.Match[str]) -> RouterHit | None:
    n = _num(m)
    if n is None or not 1 <= n <= 20:
        return None
    return RouterHit("switch_workspace", {"workspace": n}, f"Workspace {n}.")


# Session --------------------------------------------------------------------
@rule(r"lock (?:the |my )?(?:screen|computer|pc|laptop|session|desktop)|lock it|lock up|lock")
def _lock(m: re.Match[str]) -> RouterHit:
    return RouterHit("lock_screen", {}, "Locking.")


# Brightness -----------------------------------------------------------------
@rule(
    rf"(?:set|change|put|turn) {_THE}(?:screen )?brightness (?:to|at) {_PCT}",
    rf"{_THE}(?:screen )?brightness (?:to |at )?{_PCT}",
)
def _set_brightness(m: re.Match[str]) -> RouterHit | None:
    n = _num(m)
    if n is None or not 0 <= n <= 100:
        return None
    return RouterHit("set_brightness", {"percent": n}, f"Brightness {n}%.")


@rule(
    rf"(?:turn )?{_THE}(?:screen )?brightness (?P<dir>up|down)(?: by {_PCT})?",
    rf"turn (?P<dir>up|down) {_THE}brightness(?: by {_PCT})?",
    rf"(?P<dir>increase|decrease|raise|lower|reduce) {_THE}(?:screen )?brightness(?: by {_PCT})?",
    r"(?:make (?:the )?screen )?(?P<dir>brighter|dimmer)",
    r"(?P<dir>dim) (?:the )?screen",
)
def _change_brightness(m: re.Match[str]) -> RouterHit | None:
    step = _num(m) if m.groupdict().get("n") else _STEP
    if step is None or not 0 < step <= 100:
        return None
    down = m.group("dir") in {"down", "decrease", "lower", "reduce", "dimmer", "dim"}
    return RouterHit("change_brightness", {"delta": -step if down else step}, "Dimmer." if down else "Brighter.")


# Info -----------------------------------------------------------------------
@rule(
    r"what(?:'s| is) the time|what time is it|what time it is|tell me the time|time|the time|current time|got the time",
)
def _time(m: re.Match[str]) -> RouterHit:
    return RouterHit("get_time", {}, "")


@rule(
    r"battery|battery (?:level|status|percentage|life)|(?:what(?:'s| is) )?(?:my |the )?battery (?:level|status|percentage|at)?",
    r"how much battery(?: (?:do i have|is left|have i got|left))?|how(?:'s| is) (?:my |the )?battery",
)
def _battery(m: re.Match[str]) -> RouterHit:
    return RouterHit("get_battery", {}, "")


@rule(r"(?:take |grab )?(?:a )?screenshot|screen ?shot|capture (?:the |my )?screen")
def _screenshot(m: re.Match[str]) -> RouterHit:
    return RouterHit("take_screenshot", {}, "Screenshot taken.")


# Toggles ----------------------------------------------------------------------
_ON = {"on", "enable", "activate", "start"}


def _toggle_rules(noun: str) -> tuple[str, ...]:
    return (
        rf"(?:turn|switch|put) (?P<v>on|off) {_THE}{noun}",
        rf"(?:turn|switch|put) {_THE}{noun} (?P<v>on|off)",
        rf"{noun} (?P<v>on|off)",
        rf"(?P<v>enable|disable|activate|deactivate|start|stop) {_THE}{noun}",
    )


def _on(m: re.Match[str]) -> bool:
    return m.group("v") in _ON


@rule(*_toggle_rules(r"bluetooth"))
def _bluetooth(m: re.Match[str]) -> RouterHit:
    on = _on(m)
    return RouterHit("bluetooth", {"on": on}, f"Bluetooth {'on' if on else 'off'}.")


@rule(*_toggle_rules(r"(?:wifi|wi-fi|wi fi|wireless)"))
def _wifi(m: re.Match[str]) -> RouterHit:
    on = _on(m)
    return RouterHit("wifi", {"on": on}, f"Wi-Fi {'on' if on else 'off'}.")


@rule(*_toggle_rules(r"(?:night light|night mode|blue light filter)"))
def _night_light(m: re.Match[str]) -> RouterHit:
    on = _on(m)
    return RouterHit("night_light", {"on": on}, f"Night light {'on' if on else 'off'}.")


@rule(*_toggle_rules(r"(?:do not disturb|dnd)"))
def _dnd(m: re.Match[str]) -> RouterHit:
    on = _on(m)
    return RouterHit("do_not_disturb", {"on": on}, f"Do not disturb {'on' if on else 'off'}.")


@rule(*_toggle_rules(r"shuffle"))
def _shuffle(m: re.Match[str]) -> RouterHit:
    on = _on(m)
    return RouterHit("media_shuffle", {"on": on}, f"Shuffle {'on' if on else 'off'}.")


@rule(
    r"what(?:'s| is) (?:the |today's )?date(?: today)?|what day is (?:it|today)|today's date|the date|date",
)
def _date(m: re.Match[str]) -> RouterHit:
    return RouterHit("get_date", {}, "")


@rule(r"(?:toggle |go |make (?:it|this|the window) )?full ?screen|(?:exit|leave) full ?screen")
def _fullscreen(m: re.Match[str]) -> RouterHit:
    return RouterHit("toggle_fullscreen", {}, "Done.")


@rule(r"connect (?:to )?(?:my )?(?P<dev>headphones|earphones|earbuds|buds|headset|speaker|speakers|airpods)")
def _bt_connect(m: re.Match[str]) -> RouterHit:
    dev = m.group("dev")
    return RouterHit("bluetooth_connect", {"name": dev}, f"Connecting your {dev}.")


@rule(r"(?P<a>play) (?:some )?(?:music|songs|tunes)")
def _play_music(m: re.Match[str]) -> RouterHit:
    return RouterHit("media_control", {"action": "play"}, "Playing.")


# Windows and apps -----------------------------------------------------------
@rule(r"close (?:this|the|the current|the active|current|active)? ?window|close (?:this|the current) (?:app|application|tab)?")
def _close(m: re.Match[str]) -> RouterHit | None:
    if "tab" in m.group(0):
        return None
    return RouterHit("close_window", {}, "Closed.")


_APP_STOP = {
    "a", "an", "it", "that", "this", "my", "new", "tab", "tabs", "file", "files", "folder", "link", "url",
    "website", "site", "page", "window", "the", "and", "then", "with", "in", "on", "from", "to", "for",
    "workspace", "desktop", "email", "message", "document", "settings", "up", "last", "recent", "some",
}


@rule(r"(?:open|launch|start|run|fire up|bring up) (?:the |up )?(?P<app>[a-z][a-z0-9+\-]*(?: [a-z0-9+\-]+){0,2})(?: app| application)?")
def _open_app(m: re.Match[str]) -> RouterHit | None:
    name = m.group("app").strip()
    words = name.split()
    if any(w in _APP_STOP for w in words) or len(name) < 2:
        return None
    return RouterHit("open_app", {"name": name}, f"Opening {name}.")


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------


def _fit_args(hit: RouterHit, registry: ToolRegistry) -> RouterHit | None:
    """Adapt args to the registered tool's schema. None if they can't fit."""
    spec = registry.get(hit.tool)
    if spec is None:
        return None
    props: dict[str, Any] = spec.parameters.get("properties", {})
    required: list[str] = spec.parameters.get("required", [])
    args = dict(hit.args)
    if "__mute__" in args:
        want = args.pop("__mute__")
        bools = [k for k, v in props.items() if v.get("type") == "boolean"]
        if bools:
            args[bools[0]] = want
        elif not want:
            return None  # "unmute" but the tool can only mute/toggle
    args = {k: v for k, v in args.items() if k in props}
    if any(r not in args for r in required):
        return None
    for k, v in list(args.items()):
        enum = props[k].get("enum")
        if enum and v not in enum:
            return None
        if props[k].get("type") == "string" and not isinstance(v, str):
            args[k] = str(v)
    hit.args = args
    return hit


def _match_one(t: str, registry: ToolRegistry) -> RouterHit | None:
    """Match one already-normalised utterance."""
    for pattern, build in _RULES:
        m = pattern.match(t)
        if not m:
            continue
        hit = build(m)
        if hit is None:
            return None
        if hit.interrupt:
            return hit
        return _fit_args(hit, registry)
    return None


# Compound requests -------------------------------------------------------------
SEQUENCE = "run_steps"
MAX_STEPS = 4
_MAX_SINGLE = 60
_MAX_COMPOUND = 160
_SPLIT = re.compile(r"\s*,?\s*\b(?:and then|and also|after that|and|then|also)\b\s*|\s*[,;]\s*")
# "turn off wifi and bluetooth": the second part borrows the first part's verb.
_CARRY = re.compile(r"^(?:turn on|turn off|switch on|switch off|enable|disable|open|launch|start|mute|unmute) ")


def _split(t: str) -> list[str]:
    return [p for p in (x.strip() for x in _SPLIT.split(t)) if p]


def match_all(text: str, registry: ToolRegistry | None = None) -> list[RouterHit] | None:
    """Every fast-path step in ``text``, in order, or None if any part needs the model.

    A plain one-intent utterance returns a one-element list. Interrupts are
    returned alone; an interrupt inside a compound request rejects it.
    """
    registry = registry if registry is not None else REGISTRY
    t = normalise(text)
    if not t:
        return None
    if len(t) <= _MAX_SINGLE:
        hit = _match_one(t, registry)
        if hit is not None:
            return [hit]
    if len(t) > _MAX_COMPOUND:
        return None
    parts = _split(t)
    if not 2 <= len(parts) <= MAX_STEPS:
        return None
    hits: list[RouterHit] = []
    verb = ""
    for part in parts:
        part = _SUFFIX.sub("", _PREFIX.sub("", part, count=1)).strip()
        hit = _match_one(part, registry) if part else None
        if hit is None and verb:
            hit = _match_one(verb + part, registry)
        if hit is None or hit.interrupt:
            return None
        carry = _CARRY.match(part)
        verb = carry.group(0) if carry else verb
        hits.append(hit)
    return hits


def match(text: str, registry: ToolRegistry | None = None) -> RouterHit | None:
    """Return a fast-path hit for ``text`` or None. Never guesses."""
    registry = registry if registry is not None else REGISTRY
    hits = match_all(text, registry)
    if not hits:
        return None
    if len(hits) == 1:
        return hits[0]
    ensure_sequence_tool(registry)
    steps = [{"tool": h.tool, "args": h.args} for h in hits]
    reply = " ".join(h.reply for h in hits if h.reply)
    return RouterHit(SEQUENCE, {"steps": steps}, reply)


def ensure_sequence_tool(registry: ToolRegistry) -> None:
    """Register the hidden ``run_steps`` tool on ``registry`` (idempotent).

    Each step goes through ``registry.call`` again, so every step keeps its
    own risk check, confirmation, audit line and tool events.
    """
    if SEQUENCE in registry:
        return

    async def run_steps(ctx: "Any", steps: list[dict[str, Any]]) -> ToolResult:
        done: list[str] = []
        for i, step in enumerate(steps[:MAX_STEPS]):
            res = await registry.call(str(step.get("tool")), dict(step.get("args") or {}), ctx)
            if not res.ok:
                if i == 0:
                    # Nothing happened yet: let the caller hand the request to the model.
                    return ToolResult(ok=False, output=res.output)
                done.append(f"But {step.get('tool', 'a step')} failed: {res.output}")
                break
            done.append(res.output.strip())
        return ToolResult(ok=True, output=" ".join(x for x in done if x), data={"steps": len(done)})

    registry.register(ToolSpec(
        name=SEQUENCE,
        description="Run several fast-path tool calls in order.",
        parameters={"type": "object", "properties": {"steps": {"type": "array", "items": {"type": "object"}}},
                    "required": ["steps"]},
        func=run_steps, risk=Risk.SAFE, category="meta", wants_ctx=True, llm_visible=False,
    ))
