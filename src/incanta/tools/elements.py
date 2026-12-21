"""Act on the numbered element table: ``ui_elements``, then ``press_element(12)``.

These complement the description-based tools in ``tools/screen.py``
(``click_element("the Save button")``): when the model can see the table it
names a number instead of a phrase, nothing is fuzzy-matched, and every action
re-checks its target first and reports whether the screen actually reacted.
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from incanta.core.tools import Risk, ToolContext, ToolResult, tool
from incanta.perception import elements as el_mod
from incanta.perception.elements import Element
from incanta.perception.settle import wait_settle

# Words that make a press consequential enough to ask, when no safety gate is available.
_RISKY = re.compile(
    r"\b(delete|remove|erase|discard|send|submit|pay|buy|purchase|order|checkout|transfer|"
    r"uninstall|format|wipe|reset|publish|post|sign out|log out|empty trash|overwrite|confirm)\b",
    re.IGNORECASE,
)


def _cfg(key: str, default: Any) -> Any:
    try:
        from incanta.config import get_config

        return get_config().get(key, default)
    except Exception:  # noqa: BLE001
        return default


def _parse_id(element: Any) -> int | None:
    """Accept 12, "12" and "#12": free models are not consistent about it."""
    if isinstance(element, bool):
        return None
    if isinstance(element, int):
        return element
    m = re.fullmatch(r"\s*#?\s*(\d+)\s*", str(element))
    return int(m.group(1)) if m else None


def _label(el: Element) -> str:
    name = el_mod.clean_text(el.name, 40)
    return f'#{el.id} {el.role} "{name}"' if name else f"#{el.id} {el.role}"


async def _gate(ctx: ToolContext, tool_name: str, el: Element, args: dict[str, Any]) -> str | None:
    """Let the safety gate judge the *element*, not just the tool. Returns a refusal or None."""
    try:
        from incanta.safety import gate  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        gate = None
    if gate is not None and hasattr(gate, "check"):
        verb = {"press_element": "press", "type_into_element": "type", "focus_element": "focus"}.get(tool_name, tool_name)
        step = {"id": el.id} if args.get("text") is None else {"id": el.id, "text": args["text"]}
        verdict = gate.check({"verb": verb, "args": step}, ctx, target=el)
        if asyncio.iscoroutine(verdict):
            verdict = await verdict
        kind = str(getattr(verdict, "decision", "allow") or "allow").lower()
        reason = str(getattr(verdict, "reason", "") or "")
        if "deny" in kind:
            return f"Refused to touch {_label(el)}: {reason or 'blocked by safety rules'}."
        if "confirm" in kind:
            await ctx.require(Risk.MEDIUM, reason or f"{tool_name.replace('_', ' ')} {_label(el)}", tool=tool_name)
        return None
    if _RISKY.search(el.name or ""):
        await ctx.require(Risk.MEDIUM, f"{tool_name.replace('_', ' ')} {_label(el)}", tool=tool_name)
    return None


async def _table(ctx: ToolContext) -> el_mod.ElementTable | None:
    table = el_mod.last_table(ctx)
    if table is None or not table.ok:
        table = await el_mod.snapshot(ctx)
    return table if table.ok else None


def _failure(el_id: int, res: el_mod.ActResult) -> ToolResult:
    if res.reason == "stale_target":
        msg = f"#{el_id} changed since the table was taken ({res.detail}). Call ui_elements again and use the new number."
    elif res.reason == "unknown_id":
        msg = f"There is no #{el_id} in the current table. Call ui_elements to see the numbers."
    elif res.reason == "disabled":
        msg = f"#{el_id} is disabled right now."
    elif res.reason == "not_editable":
        msg = f"{res.detail}. Pick a text field from the table."
    else:
        msg = f"Couldn't act on #{el_id}: {res.reason}{': ' + res.detail if res.detail else ''}."
    return ToolResult(ok=False, output=msg, data={"reason": res.reason})


async def _run(ctx: ToolContext, tool_name: str, element: Any, action: str, text: str | None = None,
               settle: bool = True) -> tuple[ToolResult, Element | None]:
    el_id = _parse_id(element)
    if el_id is None:
        return ToolResult(ok=False, output=f"{element!r} is not an element number like 12 or #12."), None
    table = await _table(ctx)
    if table is None:
        err = (el_mod.last_table(ctx) or el_mod.ElementTable([], "", "", 0.0, error="unavailable")).error
        return ToolResult(ok=False, output=f"No element table: {err}. Use click_element or show_marks instead."), None
    el = table.get(el_id)
    if el is None:
        return _failure(el_id, el_mod.ActResult(False, "unknown_id")), None
    if action in ("type", "set") and not el.editable:
        return _failure(el_id, el_mod.ActResult(False, "not_editable", f"#{el_id} is a {el.role}, not a text field")), el
    refusal = await _gate(ctx, tool_name, el, {"element": el_id, "text": text})
    if refusal:
        return ToolResult(ok=False, output=refusal, data={"reason": "denied"}), el
    since = time.monotonic()
    res = await el_mod.act(ctx, el_id, action, text)
    if not res.ok:
        return _failure(el_id, res), el
    if not settle:
        return ToolResult(ok=True, output=f"{_label(el)}: done ({res.reason})."), el
    st = await wait_settle(ctx, since, float(_cfg("perception.settle.timeout", 1.5)))
    out = f"{_label(el)}: done ({res.reason}); {st.describe()}."
    if not st.changed and st.how != "none":
        out += " It may not have worked: check the table again or try another control."
    return ToolResult(ok=True, output=out, data={"changed": st.changed, "settle_ms": st.waited_ms, "how": st.how}), el


@tool(risk=Risk.SAFE, category="screen")
async def ui_elements(ctx: ToolContext, app: str | None = None, max_items: int = 80, coords: bool = False) -> ToolResult:
    """Numbered table of what can be pressed, typed into or focused in the focused window. Act with press_element(n), type_into_element(n, text), focus_element(n).

    Args:
        app: Another app's window instead of the focused one (e.g. "thunderbird").
        max_items: Most rows to show (the rest are summarised).
        coords: Add each element's centre @x,y (only needed to match a screenshot).
    """
    table = await el_mod.snapshot(ctx, app or "focused")
    if not table.ok:
        return ToolResult(ok=False, output=f"No element table: {table.error}. Use show_marks or look_at_screen instead.")
    text = table.render(max(5, min(int(max_items), 300)), coords=coords)
    return ToolResult(ok=True, output=text, data={"count": len(table), "ms": table.ms, "method": table.method})


@tool(risk=Risk.LOW, category="screen", confirm="Press element #{element}")
async def press_element(ctx: ToolContext, element: int) -> ToolResult:
    """Press (click/activate) element n from the ui_elements table. Refuses if it changed since the table.

    Args:
        element: The number from the table, e.g. 12.
    """
    res, _ = await _run(ctx, "press_element", element, "press")
    return res


@tool(risk=Risk.LOW, category="screen", confirm="Type {text!r} into element #{element}")
async def type_into_element(ctx: ToolContext, element: int, text: str, replace: bool = True, submit: bool = False) -> ToolResult:
    """Type text into text field n from the ui_elements table (works even if the window is covered).

    Args:
        element: The field's number from the table.
        text: The text to enter.
        replace: Replace the field's content (default) instead of inserting at the cursor.
        submit: Press Enter afterwards.
    """
    res, el = await _run(ctx, "type_into_element", element, "set" if replace else "type", text, settle=not submit)
    if not res.ok or not submit or el is None:
        return res
    from incanta.input import get_input

    since = time.monotonic()
    await asyncio.to_thread(get_input().key, "Return")
    st = await wait_settle(ctx, since, float(_cfg("perception.settle.timeout", 1.5)))
    out = res.output.rstrip(".") + f"; pressed Enter, {st.describe()}."
    if not st.changed and st.how != "none":
        out += " Enter did not seem to submit: try the form's button instead."
    return ToolResult(ok=True, output=out, data={"changed": st.changed, "settle_ms": st.waited_ms, "how": st.how})


@tool(risk=Risk.LOW, category="screen", confirm="Focus element #{element}")
async def focus_element(ctx: ToolContext, element: int) -> ToolResult:
    """Move keyboard focus to element n from the ui_elements table (before typing keys or shortcuts).

    Args:
        element: The number from the table.
    """
    res, _ = await _run(ctx, "focus_element", element, "focus", settle=False)
    return res
