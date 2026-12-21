"""Numbered element table of the focused window, and acting on it by number.

The model gets a short table every UI turn::

    window "Compose - Mail" (thunderbird) 23 elements
    #1 button "Send"
    #4 textbox "To" = "ana@example.org" [focused]
    #9 checkbox "Encrypt" [checked]

and answers with ``press #1`` instead of guessing pixels. Three things make that
reliable:

* **Stable ids.** Each element is keyed by its accessibility object path, and
  the key -> number map lives in ``ctx.state`` for as long as the same window
  stays focused, so ``#12`` still means the same button on the next turn.
* **Re-check before acting.** :func:`act` asks the helper to re-read the element
  and refuses with ``stale_target`` if its role, name or position changed since
  the table was taken (a list that scrolled, a dialog that replaced the view).
* **Privacy.** Password fields and anything under them never enter the table;
  neither do hidden or scrolled-out nodes, so the model never "sees" what the
  user cannot.

The heavy lifting runs in ``atspi_helper.py`` (system Python + gi), which uses
the Collection interface where available to fetch every actionable node in one
D-Bus call.
"""

from __future__ import annotations

import asyncio
import logging
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from incanta.perception import atspi

log = logging.getLogger("incanta.perception.elements")

ACTIONS = ("press", "focus", "type", "set", "check")  # check: re-read only, do nothing

# Short role words: the table is read every turn, so every token counts.
_ROLE_SHORT = {
    "push button": "button",
    "tool button": "button",
    "split button": "button",
    "toggle button": "toggle",
    "check box": "checkbox",
    "check menu item": "menu checkbox",
    "radio button": "radio",
    "radio menu item": "menu radio",
    "page tab": "tab",
    "table cell": "cell",
    "list item": "item",
    "tree item": "treeitem",
    "combo box": "combo",
    "spin button": "spin",
    "entry": "textbox",
    "text": "textbox",
    "search box": "searchbox",
    "editbar": "textbox",
}
_TEXT_ROLES = {"entry", "text", "search box", "editbar", "combo box", "spin button"}
_SHOWN_STATES = ("focused", "checked", "selected", "pressed", "expanded")
_STATE_ALIAS = {"indeterminate": "mixed"}
_DUPLICATES_SHOWN = 3
NAME_CHARS = 48
VALUE_CHARS = 40


def _cfg(key: str, default: Any) -> Any:
    try:
        from incanta.config import get_config

        return get_config().get(key, default)
    except Exception:  # noqa: BLE001
        return default


def clean_text(text: str | None, limit: int) -> str:
    """One printable line, capped. Zero-width and direction marks are dropped, so
    "Se\u200bnd" reads as "Send" for the model and the safety gate alike."""
    if not text:
        return ""
    if not text.isprintable():
        text = "".join(ch if ch.isprintable() else ("" if unicodedata.category(ch) == "Cf" else " ") for ch in text)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Element:
    id: int
    role: str
    name: str
    value: str | None
    states: frozenset[str]
    rect: tuple[int, int, int, int]          # global logical screen px (x, y, w, h)
    app: str
    path: tuple                              # (pid, accessible object path): stable while the widget lives
    layer: str = ""                          # "menu" / "dialog" / ... when it sits in an open popup
    raw_rect: tuple[int, int, int, int] = (0, 0, 0, 0)  # as the toolkit reported it (re-check compares this)

    @property
    def key(self) -> str:
        return f"{self.path[0]}:{self.path[1]}" if len(self.path) >= 2 else ""

    @property
    def center(self) -> tuple[int, int]:
        x, y, w, h = self.rect
        return (x + w // 2, y + h // 2)

    @property
    def enabled(self) -> bool:
        return "enabled" in self.states or "sensitive" in self.states

    @property
    def editable(self) -> bool:
        return "editable" in self.states

    def contains(self, x: int, y: int) -> bool:
        ex, ey, w, h = self.rect
        return ex <= x < ex + w and ey <= y < ey + h

    def line(self, coords: bool = False) -> str:
        """``#12 button "Send" [focused]``: one compact table row."""
        role = _ROLE_SHORT.get(self.role, self.role)
        out = f"#{self.id} {role}"
        name = clean_text(self.name, NAME_CHARS)
        if name:
            out += f' "{name}"'
        if self.value is not None and (self.editable or self.role in _TEXT_ROLES):
            val = clean_text(self.value, VALUE_CHARS)
            if val and val != name:
                out += f' = "{val}"'
        flags = [_STATE_ALIAS.get(s, s) for s in (*_SHOWN_STATES, "indeterminate") if s in self.states]
        if not self.enabled:
            flags.append("disabled")
        if "read_only" in self.states and self.editable:
            flags.append("read-only")
        if flags:
            out += " [" + ",".join(flags) + "]"
        if self.layer:
            out += f" (in {self.layer})"
        if coords:
            cx, cy = self.center
            out += f" @{cx},{cy}"
        return out


def _priority(el: Element) -> int:
    """What survives the cap: open popups, focus, fields and named controls first."""
    score = 0
    if el.layer:
        score += 100
    if "focused" in el.states:
        score += 80
    if el.editable:
        score += 30
    if el.name:
        score += 20
    else:
        score -= 20
    if el.role not in ("table cell", "list item", "tree item"):
        score += 10
    if not el.enabled:
        score -= 15
    return score


@dataclass
class ElementTable:
    elements: list[Element]
    window_title: str
    app: str
    taken_at: float                          # time.monotonic() when the helper answered
    pid: int = 0
    ms: float = 0.0                          # helper time
    method: str = ""                         # "collection" | "walk"
    truncated: bool = False
    error: str = ""
    window_key: str = ""
    _by_id: dict[int, Element] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self._by_id = {e.id: e for e in self.elements}

    @property
    def ok(self) -> bool:
        return not self.error

    def __len__(self) -> int:
        return len(self.elements)

    def get(self, el_id: int) -> Element | None:
        return self._by_id.get(int(el_id))

    def at(self, x: int, y: int) -> Element | None:
        """Smallest element containing the point: maps a pixel click back to a named control."""
        hits = [e for e in self.elements if e.contains(x, y)]
        if not hits:
            return None
        return min(hits, key=lambda e: (bool(not e.layer), e.rect[2] * e.rect[3]))

    def focused(self) -> Element | None:
        return next((e for e in self.elements if "focused" in e.states), None)

    def pick(self, max_items: int) -> tuple[list[Element], int, int]:
        """Elements to show (document order), how many were dropped as duplicates, how many cut by the cap."""
        seen: dict[tuple[str, str, str | None], int] = {}
        unique: list[Element] = []
        dupes = 0
        for el in self.elements:
            sig = (el.role, clean_text(el.name, NAME_CHARS), clean_text(el.value, VALUE_CHARS) if el.value else None)
            n = seen.get(sig, 0)
            seen[sig] = n + 1
            if n >= _DUPLICATES_SHOWN and "focused" not in el.states:
                dupes += 1
                continue
            unique.append(el)
        if len(unique) <= max_items:
            return unique, dupes, 0
        order = {id(e): i for i, e in enumerate(unique)}
        keep = sorted(unique, key=lambda e: (-_priority(e), order[id(e)]))[:max_items]
        keep.sort(key=lambda e: order[id(e)])
        return keep, dupes, len(unique) - len(keep)

    def render(self, max_items: int = 80, coords: bool = False) -> str:
        """Token-lean table: a header line, then one line per element."""
        if self.error:
            return f"(no element table: {self.error})"
        title = clean_text(self.window_title, 60)
        head = f'window "{title}" ({self.app})' if title else f"window ({self.app})"
        if not self.elements:
            return head + " no actionable elements"
        shown, dupes, cut = self.pick(max(1, int(max_items)))
        hidden = 0
        try:  # password fields never reach the model; secret-looking values are masked
            from incanta.safety.privacy import filter_elements

            safe = filter_elements(shown)
            hidden, shown = len(shown) - len(safe), safe
        except Exception:  # noqa: BLE001
            log.debug("privacy filter unavailable", exc_info=True)
        lines = [f"{head} {len(self.elements)} elements"]
        lines += [e.line(coords) for e in shown]
        more = []
        if hidden:
            more.append(f"{hidden} private field{'s' if hidden != 1 else ''} hidden")
        if cut:
            more.append(f"{cut} lower-priority not shown")
        if dupes:
            more.append(f"{dupes} repeats hidden")
        if self.truncated:
            more.append("window is large; list may be partial")
        if more:
            lines.append("(" + "; ".join(more) + ")")
        return "\n".join(lines)


@dataclass(frozen=True)
class ActResult:
    ok: bool
    reason: str                              # method on success; stale_target | unknown_id | disabled | ... on failure
    detail: str = ""


# ---------------------------------------------------------------------------
# Stable numbering
# ---------------------------------------------------------------------------

_GLOBAL_STATE: dict[str, Any] = {}
_MAX_REMEMBERED = 3000


def _state(ctx: Any) -> dict[str, Any]:
    st = getattr(ctx, "state", None)
    return st if isinstance(st, dict) else _GLOBAL_STATE


def _assign_ids(ctx: Any, window_key: str, keys: list[str]) -> list[int]:
    """Same window + same accessible -> same number; new elements get fresh numbers.

    Numbers are never reused for a different element within one window, so a
    stale ``#12`` cannot silently hit a newcomer: it resolves to nothing.
    """
    st = _state(ctx)
    reg = st.get("_element_ids")
    if not reg or reg.get("window") != window_key or len(reg["ids"]) > _MAX_REMEMBERED:
        reg = {"window": window_key, "ids": {}, "next": 1}
        st["_element_ids"] = reg
    ids: dict[str, int] = reg["ids"]
    out = []
    for k in keys:
        n = ids.get(k)
        if n is None:
            n = reg["next"]
            reg["next"] = n + 1
            ids[k] = n
        out.append(n)
    return out


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------


def _window_for(scope: str) -> Any:
    if scope and scope != "focused":
        try:
            return atspi._match_window_for_app(scope)
        except Exception:  # noqa: BLE001
            return None
    return atspi.active_window()


def _snapshot_sync(ctx: Any, scope: str) -> ElementTable:
    now = time.monotonic
    if not atspi.enabled():
        return ElementTable([], "", "", now(), error="accessibility is disabled (perception.atspi.enabled)")
    win = _window_for(scope)
    title = getattr(win, "title", "") or ""
    req: dict[str, Any] = {
        "max_elements": int(_cfg("perception.elements.max_scan", 1000)),
        "budget_ms": int(_cfg("perception.elements.budget_ms", 400)),
        "watch": bool(_cfg("perception.settle.atspi_events", True)),
    }
    if win is not None and getattr(win, "pid", None):
        req["pid"] = int(win.pid)
        req["title"] = title or None
    app_hint = scope if scope and scope != "focused" else (getattr(win, "app_id", "") or None)
    if app_hint:
        req["app"] = app_hint
    if "pid" not in req and "app" not in req:
        return ElementTable([], title, "", now(), error="no focused window")
    try:
        resp = atspi.client().request("elements", timeout=float(_cfg("perception.elements.timeout", 4.0)), **req)
    except Exception as e:  # noqa: BLE001
        return ElementTable([], title, app_hint or "", now(), error=f"accessibility helper failed: {e}")
    if not resp.get("ok"):
        err = str(resp.get("error") or "snapshot failed")
        if "not on the accessibility bus" in err:
            who = app_hint or "this app"
            err = f"{who} exposes no accessibility tree ({atspi.doctor_hint(who)})"
        return ElementTable([], title, app_hint or "", now(), error=err)
    return _build_table(ctx, resp, win, title)


def _build_table(ctx: Any, resp: dict[str, Any], win: Any, title: str) -> ElementTable:
    pid = int(resp.get("pid") or 0)
    if win is not None and getattr(win, "pid", None) and pid and int(win.pid) != pid:
        win = None  # matched another process by name: its geometry would mislead
    frame = resp.get("frame") or {}
    dx, dy = atspi.compute_offset(frame.get("screen"), win)
    rows: list[tuple[dict[str, Any], tuple[int, int, int, int], tuple[int, int, int, int]]] = []
    for d in resp.get("elements") or []:
        if d.get("r") == "password text" or not d.get("k"):
            continue  # the helper drops these too; belt and braces
        raw = tuple(int(v) for v in (d.get("b") or (0, 0, 0, 0)))[:4]
        moved = (raw[0] + dx, raw[1] + dy, raw[2], raw[3])
        rect = moved if d.get("l") else atspi._clip(moved, win)  # popups may hang outside the window
        if rect is None:
            continue
        rows.append((d, rect, raw))  # type: ignore[arg-type]
    window_key = f"{pid}:{frame.get('key') or frame.get('index', '')}"
    ids = _assign_ids(ctx, window_key, [str(d["k"]) for d, _, _ in rows])
    elements = []
    for n, (d, rect, raw) in zip(ids, rows):
        p, _, objpath = str(d["k"]).partition(":")
        elements.append(Element(
            id=n,
            role=str(d.get("r") or ""),
            name=str(d.get("n") or ""),
            value=d.get("v"),
            states=frozenset(d.get("s") or ()),
            rect=rect,
            app=str(resp.get("app") or ""),
            path=(int(p) if p.isdigit() else p, objpath),
            layer=str(d.get("l") or ""),
            raw_rect=raw,
        ))
    return ElementTable(
        elements,
        title or str(frame.get("name") or ""),
        str(resp.get("app") or getattr(win, "app_id", "") or ""),
        time.monotonic(),
        pid=pid,
        ms=float(resp.get("ms") or 0.0),
        method=str(resp.get("method") or ""),
        truncated=bool(resp.get("truncated")),
        window_key=window_key,
    )


async def snapshot(ctx: Any, scope: str = "focused") -> ElementTable:
    """Actionable elements of the focused window (or of app ``scope``), numbered stably.

    Never raises: failures come back as an empty table whose ``error`` says why
    (no tree, helper missing, ...), so callers can fall back to vision.
    """
    table = await asyncio.to_thread(_snapshot_sync, ctx, scope)
    st = _state(ctx)
    st["element_table"] = table
    return table


def last_table(ctx: Any) -> ElementTable | None:
    t = _state(ctx).get("element_table")
    return t if isinstance(t, ElementTable) else None


async def turn_context(ctx: Any, max_items: int | None = None) -> str:
    """The table text to attach to a UI turn (fresh snapshot)."""
    table = await snapshot(ctx)
    return table.render(int(max_items or _cfg("perception.elements.max_items", 80)))


# ---------------------------------------------------------------------------
# Acting
# ---------------------------------------------------------------------------


def _act_sync(el: Element, action: str, text: str | None) -> dict[str, Any]:
    return atspi.client().request(
        "el_act",
        timeout=float(_cfg("perception.elements.timeout", 4.0)),
        key=el.key,
        action=action,
        role=el.role,
        name=el.name,
        rect=list(el.raw_rect),
        text=text,
    )


async def act(ctx: Any, el_id: int, action: str, text: str | None = None) -> ActResult:
    """Do ``action`` (press | focus | type | set) on element ``el_id`` of the last table.

    The helper re-reads the element first and refuses with ``stale_target`` if
    its role, name or position changed, so a list that scrolled or a dialog
    that popped up cannot turn "press #12" into a click on something else.
    """
    if action not in ACTIONS:
        return ActResult(False, "bad_action", f"action must be one of {', '.join(ACTIONS)}")
    if action in ("type", "set") and text is None:
        return ActResult(False, "bad_action", "type/set need text")
    table = last_table(ctx)
    if table is None or not table.ok:
        return ActResult(False, "no_table", "take an element table first (ui_elements)")
    el = table.get(el_id)
    if el is None:
        return ActResult(False, "unknown_id", f"#{el_id} is not in the current table")
    if action in ("type", "set") and not el.editable:
        return ActResult(False, "not_editable", f"#{el_id} is a {el.role}, not a text field")
    try:
        resp = await asyncio.to_thread(_act_sync, el, action, text)
    except Exception as e:  # noqa: BLE001
        return ActResult(False, "unavailable", f"accessibility helper failed: {e}")
    if resp.get("ok"):
        emit = getattr(ctx, "emit", None)
        if callable(emit):
            try:
                emit("input_posted", t=time.monotonic(), via="atspi", element=el.id, action=action)
            except Exception:  # noqa: BLE001
                log.debug("input_posted emit failed", exc_info=True)
        return ActResult(True, str(resp.get("method") or "atspi"))
    return ActResult(False, str(resp.get("error") or "failed"), str(resp.get("detail") or ""))
