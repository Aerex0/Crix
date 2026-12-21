"""Line commands for screen mode: grammar and a lenient incremental parser.

In screen mode the model answers with one command per line, and each line is
run the moment its newline arrives, so the first click happens while the model
is still writing the rest of its reply.

    press #N                  act on element N of the table the model was shown
    type #N "text"            set or type text into element N
    focus #N                  give element N the keyboard focus
    click X Y [right|middle] [xN]
    double X Y
    drag X1 Y1 X2 Y2
    scroll down|up|left|right [N]       scroll X Y down [N]       scroll X Y DX DY
    key ctrl+s                (also `press enter`: `press` without `#` is a key)
    type "text"               type into whatever has the focus
    wait MS                   capped at MAX_WAIT_MS
    open "app or url"
    call TOOL {json}  |  call TOOL key=value ...  |  call TOOL value
    inspect X Y W H           zoom into that part of the frame next turn
    say "short reply"
    done "summary"

Coordinates are pixels of the frame the model saw; the dispatcher maps them to
the screen. Element lines are only valid when the id is in the table the model
was shown, so a model cannot act on an element it never saw.

Models are sloppy with formats, especially small free ones, so the parser
accepts bullets, numbering, code fences, backticks, `click(10, 20)`, commas
between numbers, smart quotes and a trailing colon after the verb. Lines that
do not start with a verb are prose and are ignored.
"""

from __future__ import annotations

import json
import re
from collections.abc import Container
from dataclasses import dataclass, field
from typing import Any

MAX_WAIT_MS = 5_000
MAX_TYPE_CHARS = 2_000
MAX_TEXT_CHARS = 400        # say / done / open
MAX_CLICKS = 3
MAX_SCROLL = 25             # wheel notches
SCROLL_PX_PER_NOTCH = 100   # `scroll X Y DX DY` with big numbers means pixels

VERBS = {
    "press", "type", "focus", "click", "double", "drag", "scroll", "key", "wait",
    "open", "call", "inspect", "say", "done",
}
ALIASES = {
    "tap": "click", "left_click": "click", "leftclick": "click", "mouse_click": "click",
    "right_click": "rightclick", "rclick": "rightclick", "middle_click": "middleclick",
    "doubleclick": "double", "double_click": "double", "dblclick": "double", "dclick": "double",
    "hotkey": "key", "keys": "key", "keypress": "key", "key_press": "key", "shortcut": "key",
    "sleep": "wait", "pause": "wait",
    "finish": "done", "finished": "done", "complete": "done",
    "write": "type", "enter_text": "type", "input": "type",
    "launch": "open", "goto": "open", "go_to": "open", "navigate": "open", "visit": "open",
    "tool": "call", "run_tool": "call",
    "zoom": "inspect",
    "reply": "say", "answer": "say", "tell": "say",
    "select": "press", "activate": "press",
}
# Lines that act on an element of the table (they carry an id, no coordinates).
ELEMENT_VERBS = {"press", "focus"}
# Verbs that change the outside world; used by safety and telemetry.
MUTATING = {"press", "type", "focus", "click", "double", "drag", "scroll", "key", "open", "call"}
POINTER_VERBS = {"click", "double", "drag", "scroll", "inspect"}

_SMART = str.maketrans({"\u201c": '"', "\u201d": '"', "\u201e": '"', "\u00ab": '"', "\u00bb": '"',
                        "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u2032": "'",
                        "\u00a0": " ", "\u2212": "-", "\u2013": "-", "\u2014": "-"})
_LEAD = re.compile(r"^\s*(?:(?:[-*+\u2022>]|\d{1,3}[.)]|step\s+\d+\s*[:.)-])\s+)+", re.I)
_FUNC = re.compile(r"^([A-Za-z_]+)\s*\((.*)\)\s*;?\s*$", re.S)
_NUM = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_ID = re.compile(r"^#(\d{1,6})[:.,]?$")
_TOOL_NAME = re.compile(r"^[A-Za-z_][\w.-]{0,63}$")
_COUNT = re.compile(r"^x(\d{1,2})$", re.I)


@dataclass
class Command:
    """One parsed line. ``args`` keys depend on ``verb`` (see the module doc)."""

    verb: str
    args: dict[str, Any]
    raw: str
    index: int = 0

    @property
    def mutating(self) -> bool:
        return self.verb in MUTATING

    def describe(self) -> str:
        """The line plus the element it names, for confirm prompts and logs."""
        el = self.args.get("element")
        if el is None:
            return self.raw
        role = getattr(el, "role", "") or "element"
        name = (getattr(el, "name", "") or "")[:80]
        return f'{self.raw} ({role} "{name}")' if name else f"{self.raw} ({role})"


@dataclass
class Rejected:
    """A line that looks like a command but cannot be run as written."""

    raw: str
    reason: str
    index: int = 0


Parsed = Command | Rejected


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------


@dataclass
class _Tok:
    text: str
    quoted: bool = False


_ESCAPES = {"n": "\n", "t": "\t", '"': '"', "'": "'", "\\": "\\"}


def _tokens(s: str) -> list[_Tok]:
    """Split on spaces; "double" or 'single' quoted strings with \\n, \\t escapes.

    An unclosed quote runs to the end of the line: the model clearly meant it.
    """
    out: list[_Tok] = []
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if ch.isspace():
            i += 1
            continue
        if ch in "\"'":
            q, i, buf = ch, i + 1, []
            while i < n and s[i] != q:
                if s[i] == "\\" and i + 1 < n:
                    buf.append(_ESCAPES.get(s[i + 1], "\\" + s[i + 1]))
                    i += 2
                    continue
                buf.append(s[i])
                i += 1
            out.append(_Tok("".join(buf), True))
            i += 1
            continue
        j, buf = i, []
        while j < n and not s[j].isspace():
            if s[j] in "\"'" and j > i and s[j - 1] == "=":
                # key="two words": the value's quotes belong to this token
                end = s.find(s[j], j + 1)
                end = n if end < 0 else end
                buf.append(s[j + 1:end])
                j = end + 1
                continue
            buf.append(s[j])
            j += 1
        out.append(_Tok("".join(buf)))
        i = j
    return out


def _commas_to_spaces(s: str) -> str:
    """`10, 20` -> `10  20`, leaving commas inside quotes alone."""
    out, q = [], ""
    for ch in s:
        if q:
            q = "" if ch == q else q
        elif ch in "\"'":
            q = ch
        elif ch == ",":
            ch = " "
        out.append(ch)
    return "".join(out)


def _int(tok: _Tok | None) -> int | None:
    if tok is None or tok.quoted:
        return None
    text = tok.text[:-2] if tok.text.lower().endswith("px") else tok.text
    if not _NUM.match(text):
        return None
    return int(round(float(text)))


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------


def normalize(text: str) -> str:
    """Strip what models wrap around a command: bullets, numbers, backticks, fences."""
    s = text.translate(_SMART).strip()
    if not s or s.startswith("```") or s.startswith("~~~"):
        return ""
    s = _LEAD.sub("", s).strip().rstrip(";").strip()
    if len(s) >= 2 and s[0] == "`" and s[-1] == "`":
        s = s.strip("`").strip().rstrip(";").strip()
    m = _FUNC.match(s)
    if m and (m.group(1).lower() in VERBS or m.group(1).lower() in ALIASES):
        s = f"{m.group(1)} {m.group(2)}"
    return s


def _verb(word: str) -> str | None:
    w = word.lower().rstrip(":.!")
    w = ALIASES.get(w, w)
    return w if w in VERBS or w in {"rightclick", "middleclick"} else None


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def parse_line(text: str, elements: Any = None, *, bounds: tuple[int, int] | None = None,
               tools: Container[str] | None = None) -> Parsed | None:
    """Parse one line. ``None`` means prose or blank (ignore it).

    ``elements`` is the table the model was shown (anything with ``.get(id)``,
    or a container of ids); element lines naming an id outside it are rejected.
    ``bounds`` is the frame's (width, height): coordinates outside are rejected.
    ``tools`` (names) lets ``call`` reject unknown tools before anything runs.
    """
    s = normalize(text)
    if not s:
        return None
    head, _, rest = s.partition(" ")
    if head.endswith(","):
        return None  # "Wait, the button is grey" is prose, not a command
    verb = _verb(head)
    if verb is None:
        return None
    raw = s
    rest = rest.strip()
    # A capitalised verb is how a sentence starts ("Type your name below"), so
    # it only counts as a command when its arguments are unambiguous.
    sentence = head[:1].isupper()
    if sentence and verb in _STRING_VERBS and not _quoted_text(rest):
        return None
    try:
        return _PARSERS[verb](rest, raw, elements, bounds, tools)
    except _Bad as e:
        return None if sentence else Rejected(raw, str(e))


_STRING_VERBS = {"type", "open", "say"}


def _quoted_text(rest: str) -> bool:
    """True when the text argument is in quotes (after an optional #N)."""
    rest = re.sub(r"^#\d+[:.,]?\s*", "", rest.strip())
    return rest[:1] in {'"', "'"}


class _Bad(ValueError):
    pass


def _element(tok: _Tok | None, elements: Any) -> tuple[int, Any] | None:
    """(id, element or None) when ``tok`` is ``#N``; raises when N is not in the table."""
    if tok is None or tok.quoted:
        return None
    m = _ID.match(tok.text)
    if not m:
        return None
    el_id = int(m.group(1))
    if elements is None:
        raise _Bad(f"#{el_id}: there is no element table this turn; use coordinates")
    el = None
    if hasattr(elements, "get") and not isinstance(elements, (set, frozenset)):
        el = elements.get(el_id)
        if el is None:
            raise _Bad(f"#{el_id} is not in the element table")
    elif el_id not in elements:
        raise _Bad(f"#{el_id} is not in the element table")
    return el_id, el


def _check_xy(x: int, y: int, bounds: tuple[int, int] | None) -> None:
    if x < 0 or y < 0:
        raise _Bad(f"{x},{y} is off the screenshot")
    if bounds is not None and (x >= bounds[0] or y >= bounds[1]):
        raise _Bad(f"{x},{y} is outside the {bounds[0]}x{bounds[1]} screenshot")


def _xy(toks: list[_Tok], i: int, bounds: tuple[int, int] | None, verb: str) -> tuple[int, int]:
    x, y = _int(toks[i] if i < len(toks) else None), _int(toks[i + 1] if i + 1 < len(toks) else None)
    if x is None or y is None:
        raise _Bad(f"{verb} needs X Y pixel coordinates or #N")
    _check_xy(x, y, bounds)
    return x, y


def _text_arg(rest: str, limit: int) -> str:
    """A quoted string, or the bare rest of the line."""
    toks = _tokens(rest)
    if toks and toks[0].quoted:
        text = toks[0].text
    else:
        text = rest.strip()
    return text[:limit]


def _p_press(rest: str, raw: str, elements: Any, bounds: Any, tools: Any) -> Parsed:
    toks = _tokens(rest)
    el = _element(toks[0] if toks else None, elements)
    if el is not None:
        return Command("press", {"id": el[0], "element": el[1]}, raw)
    if not rest:
        raise _Bad("press needs #N (an element) or a key")
    return _p_key(rest, raw, elements, bounds, tools)


def _p_focus(rest: str, raw: str, elements: Any, bounds: Any, tools: Any) -> Parsed:
    toks = _tokens(rest)
    el = _element(toks[0] if toks else None, elements)
    if el is None:
        raise _Bad("focus needs #N from the element table")
    return Command("focus", {"id": el[0], "element": el[1]}, raw)


def _p_type(rest: str, raw: str, elements: Any, bounds: Any, tools: Any) -> Parsed:
    toks = _tokens(rest)
    el = _element(toks[0] if toks else None, elements)
    args: dict[str, Any] = {}
    if el is not None:
        args = {"id": el[0], "element": el[1]}
        rest = rest.strip()[len(toks[0].text):].strip()
    text = _text_arg(rest, MAX_TYPE_CHARS)
    if not text:
        raise _Bad('type needs text in quotes: type "hello"')
    args["text"] = text
    return Command("type", args, raw)


def _p_click(rest: str, raw: str, elements: Any, bounds: Any, tools: Any, *, button: str = "left") -> Parsed:
    toks = _tokens(_commas_to_spaces(rest))
    el = _element(toks[0] if toks else None, elements)
    if el is not None and button == "left":
        return Command("press", {"id": el[0], "element": el[1]}, raw)
    x, y = _xy(toks, 0, bounds, "click")
    count = 1
    for tok in toks[2:]:
        word = tok.text.lower()
        if word in {"left", "right", "middle"}:
            button = word
        elif (m := _COUNT.match(word)) or (_NUM.match(word) and not tok.quoted):
            count = int(m.group(1)) if m else int(float(word))
    return Command("click", {"x": x, "y": y, "button": button, "count": max(1, min(count, MAX_CLICKS))}, raw)


def _p_double(rest: str, raw: str, elements: Any, bounds: Any, tools: Any) -> Parsed:
    toks = _tokens(_commas_to_spaces(rest))
    x, y = _xy(toks, 0, bounds, "double")
    return Command("click", {"x": x, "y": y, "button": "left", "count": 2}, raw)


def _p_drag(rest: str, raw: str, elements: Any, bounds: Any, tools: Any) -> Parsed:
    toks = _tokens(_commas_to_spaces(rest.replace("->", " ").replace(" to ", " ")))
    x1, y1 = _xy(toks, 0, bounds, "drag")
    x2, y2 = _xy(toks, 2, bounds, "drag")
    return Command("drag", {"x1": x1, "y1": y1, "x2": x2, "y2": y2}, raw)


_DIRS = {"up", "down", "left", "right"}


def _notches(v: int) -> int:
    v = abs(v)
    if v >= 20:  # the model wrote pixels
        v = round(v / SCROLL_PX_PER_NOTCH)
    return max(1, min(v, MAX_SCROLL))


def _p_scroll(rest: str, raw: str, elements: Any, bounds: Any, tools: Any) -> Parsed:
    toks = _tokens(_commas_to_spaces(rest))
    words = [t.text.lower() for t in toks]
    args: dict[str, Any] = {}
    if len(toks) >= 2 and _int(toks[0]) is not None and _int(toks[1]) is not None:
        args["x"], args["y"] = _xy(toks, 0, bounds, "scroll")
        toks, words = toks[2:], words[2:]
    if words and words[0] in _DIRS:
        amount = _int(toks[1]) if len(toks) > 1 else None
        args.update(direction=words[0], amount=_notches(amount) if amount else 3)
        return Command("scroll", args, raw)
    if "x" in args and len(toks) >= 2 and _int(toks[0]) is not None and _int(toks[1]) is not None:
        dx, dy = _int(toks[0]) or 0, _int(toks[1]) or 0
        if dy:
            args.update(direction="down" if dy > 0 else "up", amount=_notches(dy))
        elif dx:
            args.update(direction="right" if dx > 0 else "left", amount=_notches(dx))
        else:
            raise _Bad("scroll by 0 does nothing")
        return Command("scroll", args, raw)
    raise _Bad("scroll needs a direction: scroll down 3, or scroll X Y down 3")


def _p_key(rest: str, raw: str, elements: Any, bounds: Any, tools: Any) -> Parsed:
    combo = _text_arg(rest, 80)
    combo = re.sub(r"\s*\+\s*", "+", combo).strip()
    if not combo:
        raise _Bad("key needs a key or combo: key ctrl+s")
    if " " in combo:
        # "key ctrl+a delete" is a short sequence; keep it as one line.
        parts = [p for p in re.split(r"[\s,]+", combo) if p]
        if len(parts) > 6:
            raise _Bad("key takes one combo (or a few) per line")
        combo = " ".join(parts)
    return Command("key", {"combo": combo}, raw)


def _p_wait(rest: str, raw: str, elements: Any, bounds: Any, tools: Any) -> Parsed:
    toks = _tokens(rest)
    if not toks:
        return Command("wait", {"ms": 500}, raw)
    word = toks[0].text.lower()
    m = re.match(r"^(\d+(?:\.\d+)?)(ms|s)?$", word)
    if not m:
        raise _Bad("wait needs milliseconds: wait 500")
    value = float(m.group(1))
    unit = m.group(2) or (toks[1].text.lower() if len(toks) > 1 else "ms")
    ms = value * 1000 if unit.startswith("s") else value
    return Command("wait", {"ms": int(max(0, min(ms, MAX_WAIT_MS)))}, raw)


def _p_open(rest: str, raw: str, elements: Any, bounds: Any, tools: Any) -> Parsed:
    target = _text_arg(rest, MAX_TEXT_CHARS).strip()
    if not target:
        raise _Bad('open needs an app name or a url: open "firefox"')
    return Command("open", {"target": target, "url": looks_like_url(target)}, raw)


_URL = re.compile(r"^(?:[a-z][a-z0-9+.-]*://|www\.)\S+$|^[\w-]+(?:\.[\w-]+)*\.[a-z]{2,}(?:[/:?#]\S*)?$", re.I)


def looks_like_url(text: str) -> bool:
    return bool(_URL.match(text.strip()))


def _p_call(rest: str, raw: str, elements: Any, bounds: Any, tools: Any) -> Parsed:
    name, _, tail = rest.strip().partition(" ")
    name = name.strip().rstrip(":")
    if "(" in name and name.endswith(")"):  # call set_volume(30)
        name, _, inner = name.partition("(")
        tail = inner[:-1] + " " + tail
    if not _TOOL_NAME.match(name or ""):
        raise _Bad("call needs a tool name: call set_volume percent=30")
    if tools is not None and name not in tools:
        raise _Bad(f"there is no tool named {name}")
    tail = tail.strip()
    args: dict[str, Any] = {}
    positional: list[Any] = []
    if tail.startswith("{"):
        try:
            parsed = json.loads(tail)
        except json.JSONDecodeError:
            try:
                from incanta.brain.agent import _loads_lenient

                parsed = _loads_lenient(tail)
            except ValueError as e:
                raise _Bad(f"call {name}: arguments are not valid JSON") from e
        if not isinstance(parsed, dict):
            raise _Bad(f"call {name}: arguments must be a JSON object")
        args = parsed
    else:
        for tok in _tokens(_kv_spacing(tail)):
            key, eq, value = tok.text.partition("=")
            if eq and not tok.quoted and _TOOL_NAME.match(key):
                args[key] = _unquote(value)
            else:
                positional.append(tok.text)
    return Command("call", {"tool": name, "args": args, "positional": positional}, raw)


def _kv_spacing(s: str) -> str:
    """`percent = 30` -> `percent=30` so key=value survives tokenising."""
    return re.sub(r"(\w)\s*=\s*", r"\1=", s)


def _unquote(v: str) -> str:
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return v[1:-1]
    return v


def _p_inspect(rest: str, raw: str, elements: Any, bounds: Any, tools: Any) -> Parsed:
    toks = _tokens(_commas_to_spaces(rest))
    x, y = _xy(toks, 0, bounds, "inspect")
    w, h = _int(toks[2] if len(toks) > 2 else None), _int(toks[3] if len(toks) > 3 else None)
    if not w or not h or w < 8 or h < 8:
        raise _Bad("inspect needs X Y W H (at least 8 pixels each)")
    return Command("inspect", {"x": x, "y": y, "w": w, "h": h}, raw)


def _p_say(rest: str, raw: str, elements: Any, bounds: Any, tools: Any) -> Parsed:
    text = _text_arg(rest, MAX_TEXT_CHARS)
    if not text:
        raise _Bad('say needs text: say "done"')
    return Command("say", {"text": text}, raw)


def _p_done(rest: str, raw: str, elements: Any, bounds: Any, tools: Any) -> Parsed:
    return Command("done", {"text": _text_arg(rest, MAX_TEXT_CHARS).rstrip(".") if rest else ""}, raw)


def _p_right(rest: str, raw: str, elements: Any, bounds: Any, tools: Any) -> Parsed:
    return _p_click(rest, raw, elements, bounds, tools, button="right")


def _p_middle(rest: str, raw: str, elements: Any, bounds: Any, tools: Any) -> Parsed:
    return _p_click(rest, raw, elements, bounds, tools, button="middle")


_PARSERS = {
    "press": _p_press, "type": _p_type, "focus": _p_focus, "click": _p_click, "double": _p_double,
    "drag": _p_drag, "scroll": _p_scroll, "key": _p_key, "wait": _p_wait, "open": _p_open,
    "call": _p_call, "inspect": _p_inspect, "say": _p_say, "done": _p_done,
    "rightclick": _p_right, "middleclick": _p_middle,
}


# ---------------------------------------------------------------------------
# Incremental parsing of a streamed reply
# ---------------------------------------------------------------------------


@dataclass
class LineParser:
    """Feed streamed text; get back each command as soon as its line is complete.

    Reasoning in ``<think>...</think>`` is skipped, as are fences and prose
    (kept in ``prose`` for the transcript).
    """

    elements: Any = None
    bounds: tuple[int, int] | None = None
    tools: Container[str] | None = None
    text: str = ""
    prose: list[str] = field(default_factory=list)
    _buf: str = ""
    _in_think: bool = False
    _count: int = 0

    def feed(self, delta: str) -> list[Parsed]:
        self.text += delta
        self._buf += delta
        out: list[Parsed] = []
        while True:
            cut = self._buf.find("\n")
            if cut < 0:
                break
            line, self._buf = self._buf[:cut], self._buf[cut + 1:]
            item = self._line(line)
            if item is not None:
                out.append(item)
        return out

    def flush(self) -> list[Parsed]:
        """The last line, which has no newline after it."""
        line, self._buf = self._buf, ""
        item = self._line(line)
        return [item] if item is not None else []

    def _line(self, line: str) -> Parsed | None:
        line = line.rstrip("\r")
        line = self._strip_think(line)
        if not line.strip():
            return None
        item = parse_line(line, self.elements, bounds=self.bounds, tools=self.tools)
        if item is None:
            if normalize(line):
                self.prose.append(line.strip())
            return None
        self._count += 1
        item.index = self._count
        return item

    def _strip_think(self, line: str) -> str:
        kept = ""
        while line:
            if self._in_think:
                end = line.find("</think>")
                if end < 0:
                    return kept
                line, self._in_think = line[end + len("</think>"):], False
            else:
                start = line.find("<think>")
                if start < 0:
                    return kept + line
                kept, line, self._in_think = kept + line[:start], line[start + len("<think>"):], True
        return kept


def to_screen(frame: Any, x: float, y: float) -> tuple[int, int]:
    """Frame pixels -> screen pixels: ``origin + px / scale`` (contract of ``Frame``)."""
    if frame is None:
        return int(round(x)), int(round(y))
    mapper = getattr(frame, "to_screen", None)
    if callable(mapper):  # a capture Frame knows its own mapping
        sx, sy = mapper(x, y)
        return int(sx), int(sy)
    scale = float(getattr(frame, "scale", 1.0) or 1.0)
    ox, oy = getattr(frame, "origin", (0, 0)) or (0, 0)
    return int(round(ox + x / scale)), int(round(oy + y / scale))


__all__ = [
    "Command", "ELEMENT_VERBS", "LineParser", "MAX_WAIT_MS", "MUTATING", "Parsed", "Rejected", "VERBS",
    "looks_like_url", "normalize", "parse_line", "to_screen",
]
