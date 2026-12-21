"""Screen tools: see the screen, read it, and operate any app's UI by description.

Backends live in ``incanta.perception`` (screen capture, AT-SPI, set-of-marks, vision grounding).
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Literal

from incanta.core.tools import Risk, ToolContext, ToolResult, tool
from incanta.perception import atspi, marks, screen, vision
from incanta.perception.settle import wait_settle

Action = Literal["click", "double_click", "right_click", "focus", "toggle", "select", "expand"]


def _cfg(key: str, default):  # noqa: ANN001
    try:
        from incanta.config import get_config

        return get_config().get(key, default)
    except Exception:  # noqa: BLE001
        return default


def _fingerprint(snap: atspi.Snapshot) -> dict:
    focused = next((e for e in snap.elements if "focused" in e.states), None)
    by_id = {e.id: e for e in snap.elements}
    items = {(e.role, e.label) for e in snap.elements if e.label}
    states = {e.id: tuple(sorted(s for s in e.states if s in {"checked", "selected", "pressed", "expanded"})) for e in snap.elements}
    title = getattr(snap.window, "title", "") if snap.window is not None else ""
    return {"focused": focused, "items": items, "states": states, "by_id": by_id, "title": title, "app": snap.app}


def describe_change(before: dict, after: dict) -> str:
    """Short human summary of what changed between two fingerprints."""
    out = []
    if before.get("title") != after.get("title") and after.get("title"):
        out.append(f"window is now '{after['title'][:60]}'")
    b_ids, a_ids = before.get("by_id", {}), after.get("by_id", {})
    edited = []
    for eid, el in a_ids.items():
        old = b_ids.get(eid)
        if old is not None and old.role == el.role and (old.text or old.name) != (el.text or el.name):
            edited.append((old, el))
    edited_labels = {(o.role, o.label) for o, _ in edited} | {(n.role, n.label) for _, n in edited}
    for _, el in edited[:2]:
        out.append(f"{el.role} now reads '{(el.text or el.name)[:40]}'")
    added = after["items"] - before["items"] - edited_labels
    removed = before["items"] - after["items"] - edited_labels
    if added:
        names = [lab for _, lab in list(added)[:4]]
        out.append(f"{len(added)} new element(s) appeared ({', '.join(repr(n[:30]) for n in names)})")
    if removed:
        out.append(f"{len(removed)} element(s) disappeared")
    for eid, st in after["states"].items():
        old = before["states"].get(eid)
        if old is not None and old != st:
            out.append(f"'{a_ids[eid].label[:30]}' is now {','.join(st) or 'unchecked/unselected'}")
            break
    fb, fa = before.get("focused"), after.get("focused")
    if fa is not None and (fb is None or fb.id != fa.id):
        out.append(f"focus moved to {fa.role} '{fa.label[:30]}'")
    return "; ".join(out[:4])


async def _verify(before: atspi.Snapshot | None, ctx: ToolContext | None = None, since: float | None = None) -> str:
    """What changed after an action. Waits for the first sign of a reaction (frame ring,
    accessibility events, screenshot diff) instead of a fixed nap, capped by ``perception.verify_delay``."""
    if before is None or not before.ok:
        return ""
    cap = float(_cfg("perception.verify_delay", 0.45))
    if since is not None:
        try:
            await wait_settle(ctx, since, max(cap, float(_cfg("perception.settle.timeout", 1.5))))
        except Exception:  # noqa: BLE001
            await asyncio.sleep(cap)
    else:
        await asyncio.sleep(cap)
    after = await asyncio.to_thread(atspi.snapshot_full)
    if not after.ok:
        return "the window changed (new window or app has no accessibility tree)"
    if after.pid != before.pid:
        return f"now in {after.app or 'another window'}"
    change = describe_change(_fingerprint(before), _fingerprint(after))
    return change or "no visible change in the accessibility tree yet"


def _input():
    from incanta.input import get_input

    return get_input()


async def _click_xy(x: int, y: int, action: str) -> None:
    inp = _input()
    button = "right" if action == "right_click" else "left"
    count = 2 if action == "double_click" else 1
    await asyncio.to_thread(inp.click, x, y, button, count)


# ---------------------------------------------------------------------------
# Seeing
# ---------------------------------------------------------------------------


@tool(risk=Risk.SAFE, category="screen")
async def look_at_screen(ctx: ToolContext, question: str | None = None, window_only: bool = False) -> ToolResult:
    """Look at the screen. Use for "what's on my screen", "what does this error say", or before operating an unfamiliar app.

    Args:
        question: What to find out (e.g. "what does the error dialog say?"). Optional.
        window_only: Only look at the focused window.
    """
    img, win = await asyncio.to_thread(vision.capture_scope, "window" if window_only else "screen")
    png = await asyncio.to_thread(screen.to_png_bytes, img, int(_cfg("perception.vision.max_side", 1568)))
    parts = []
    if win is None:
        win = await asyncio.to_thread(atspi.active_window)
    if win is not None:
        parts.append(f"Focused: {getattr(win, 'app_id', '')} '{getattr(win, 'title', '')[:80]}'.")
    if question and vision.vision_enabled():
        try:
            answer = await vision.describe(question, ctx, img=img)
            parts.append(answer)
        except Exception as e:  # noqa: BLE001
            parts.append(f"(Vision model unavailable: {type(e).__name__}: {str(e)[:120]}.)")
    else:
        snap = await asyncio.to_thread(atspi.snapshot_full)
        if snap.ok and snap.elements:
            parts.append(f"{len(snap.elements)} interactive elements, e.g. " + ", ".join(
                f"{e.role} '{e.label[:25]}'" for e in snap.elements if e.label)[:300])
    parts.append(f"Screenshot {img.width}x{img.height} attached.")
    return ToolResult(ok=True, output=" ".join(parts), image=png, data={"size": img.size})


@tool(risk=Risk.SAFE, category="screen")
async def read_screen_text(ctx: ToolContext, window_only: bool = True) -> ToolResult:
    """Read the text visible on screen (accessibility tree, then OCR, then the vision model).

    Args:
        window_only: Only the focused window (default) instead of the whole screen.
    """
    snap = await asyncio.to_thread(atspi.snapshot_full, None, None, False)
    lines: list[str] = []
    if snap.ok:
        seen = set()
        for e in snap.elements:
            for t in (e.name, e.text):
                if t and t not in seen and len(t.strip()) > 1:
                    seen.add(t)
                    lines.append(t.strip())
    if len(" ".join(lines)) > 40:
        text = "\n".join(lines)
        return ToolResult(ok=True, output=text[:6000], data={"source": "atspi"})
    img, _ = await asyncio.to_thread(vision.capture_scope, "window" if window_only else "screen")
    ok, why = screen.ocr_available()
    if ok:
        text = await asyncio.to_thread(screen.ocr, img)
        if text:
            return ToolResult(ok=True, output=text[:6000], data={"source": "ocr"})
    if vision.vision_enabled():
        try:
            text = await vision.describe("Transcribe all readable text on the screen, top to bottom. Output only the text.", ctx, img=img)
            return ToolResult(ok=True, output=text[:6000], data={"source": "vision"})
        except Exception as e:  # noqa: BLE001
            return ToolResult(ok=False, output=f"Couldn't read the screen: no accessibility text, {why or 'OCR found nothing'}, vision failed ({e}).")
    return ToolResult(ok=False, output=f"Couldn't read the screen text: no accessibility text and {why or 'OCR found nothing'}.")


@tool(risk=Risk.SAFE, category="screen")
async def list_ui_elements(ctx: ToolContext, app: str | None = None, role: str | None = None, query: str | None = None) -> ToolResult:
    """List clickable/editable elements of the focused window (or an app), one per line with ids usable by click_element.

    Args:
        app: App name to inspect instead of the focused window (e.g. "firefox").
        role: Only this kind: button, field, checkbox, link, tab, menu item, list item...
        query: Only elements whose name roughly matches this.
    """
    snap = await asyncio.to_thread(atspi.snapshot_full, app)
    if not snap.ok:
        return ToolResult(ok=False, output=f"No accessibility tree: {snap.error}. Try show_marks or look_at_screen instead.")
    els = snap.elements
    if role:
        els = [e for e in els if atspi._role_ok(role, e.role)]
    if query:
        els = atspi.find(query, elements=els, min_score=55, limit=40)
    ctx.state["ui_elements"] = {e.id: e for e in els}
    head = f"{snap.app} ({len(els)} elements, {snap.ms:.0f} ms):"
    return ToolResult(ok=True, output=head + "\n" + atspi.format_elements(els, int(_cfg("perception.list_limit", 120))),
                      data=[e.__dict__ for e in els])


# ---------------------------------------------------------------------------
# Acting
# ---------------------------------------------------------------------------


@tool(risk=Risk.LOW, category="screen", confirm="Click {description}")
async def click_element(ctx: ToolContext, description: str, action: Action = "click", role: str | None = None) -> ToolResult:
    """Click a UI element described in words ("the Save button", "Wi-Fi toggle", "Downloads in the sidebar") or by an id from list_ui_elements.

    Args:
        description: What to click: visible text/label, or an element id like "1234/0.2.1".
        action: click, double_click, right_click, focus, toggle, select or expand.
        role: Optional kind hint: button, link, tab, checkbox, menu item...
    """
    before = await asyncio.to_thread(atspi.snapshot_full)
    el = None
    if "/" in description and description.split("/")[0].isdigit():
        el = (ctx.state.get("ui_elements") or {}).get(description) or atspi.get_by_id(description, before.elements)
    if el is not None:
        target = vision.Target(*el.center, el.bbox, "atspi", el.label, 1.0, element=el)
    else:
        target = await vision.locate(description, ctx, role=role)
        if target.source == "atspi" and "(ambiguous)" in target.note:
            alts = atspi.find(description, role=role, elements=before.elements, limit=6)
            if len(alts) > 1:
                ctx.state["ui_elements"] = {e.id: e for e in alts}
                return ToolResult(ok=False, output=f"Several elements match {description!r}; say which (or pass its id):\n" + atspi.format_elements(alts))
    since = time.monotonic()
    if target.element is not None and action in ("click", "focus", "toggle", "select", "expand"):
        res = await asyncio.to_thread(atspi.act, target.element, action)
        if not res.ok:
            return ToolResult(ok=False, output=f"Found {target.describe()} but couldn't {action} it: {res.detail}")
        how = res.method
    else:
        await _click_xy(target.x, target.y, action)
        how = f"{action} at {target.x},{target.y}"
    change = await _verify(before, ctx, since)
    ctx.state["last_target"] = {"x": target.x, "y": target.y, "label": target.label, "source": target.source}
    msg = f"Clicked {target.label or description!r} ({target.source}, {how})."
    if change:
        msg += f" Result: {change}."
    if target.confidence < 0.6:
        msg += " (Low confidence; check with look_at_screen if unsure.)"
    return ToolResult(ok=True, output=msg, data={"x": target.x, "y": target.y, "source": target.source})


@tool(risk=Risk.LOW, category="screen", confirm="Type {text!r} into {field_description}")
async def type_into(ctx: ToolContext, field_description: str, text: str, submit: bool = False) -> ToolResult:
    """Type text into a field described in words ("the search box", "To field", "password").

    Args:
        field_description: Which field, by its label or placeholder.
        text: Text to enter (replaces the field's content).
        submit: Press Enter afterwards.
    """
    before = await asyncio.to_thread(atspi.snapshot_full)
    target = None
    if before.ok:
        fields = [e for e in before.elements if e.editable or e.role in {"entry", "text", "password text", "combo box", "spin button"}]
        target = await vision.locate_atspi(field_description, elements=fields)
        if target is None and len(fields) == 1:
            el = fields[0]
            target = vision.Target(*el.center, el.bbox, "atspi", el.label or el.role, 0.6, element=el)
    if target is None:
        target = await vision.locate(field_description, ctx, role="field")
    method = ""
    if target.element is not None:
        res = await asyncio.to_thread(atspi.act, target.element, "set_text", text)
        if not res.ok:
            return ToolResult(ok=False, output=f"Found the field but couldn't type into it: {res.detail}")
        method = res.method
        since = time.monotonic()
        if submit:
            await asyncio.to_thread(_input().key, "Return")
    else:
        inp = _input()
        await asyncio.to_thread(inp.click, target.x, target.y, "left", 1)
        await asyncio.sleep(0.08)
        await asyncio.to_thread(inp.key, "ctrl+a")
        await asyncio.to_thread(inp.type_text, text)
        since = time.monotonic()
        if submit:
            await asyncio.to_thread(inp.key, "Return")
        method = f"typed at {target.x},{target.y}"
    change = await _verify(before, ctx, since) if submit else ""
    msg = f"Typed into {target.label or field_description!r} ({method})."
    if change:
        msg += f" Result: {change}."
    return ToolResult(ok=True, output=msg)


@tool(risk=Risk.SAFE, category="screen")
async def show_marks(ctx: ToolContext, window_only: bool = True) -> ToolResult:
    """Screenshot with numbered boxes on clickable things; then use click_mark(n). Best for apps without an accessibility tree.

    Args:
        window_only: Only the focused window (default) instead of the whole screen.
    """
    img, _ = await asyncio.to_thread(vision.capture_scope, "window" if window_only else "screen")
    snap = await asyncio.to_thread(atspi.snapshot_full)
    ms = await asyncio.to_thread(marks.build_marks, img, snap.elements if snap.ok else None)
    marks.store(ctx, ms)
    png = await asyncio.to_thread(screen.to_png_bytes, ms.image, int(_cfg("perception.vision.max_side", 1568)))
    legend = ms.legend(60)
    return ToolResult(ok=True, output=f"{len(ms.marks)} marks. Call click_mark(n).\n{legend}", image=png,
                      data={n: m.to_dict() for n, m in ms.marks.items()})


@tool(risk=Risk.LOW, category="screen", confirm="Click mark {n}")
async def click_mark(ctx: ToolContext, n: int, action: Action = "click") -> ToolResult:
    """Click the element with number n from the last show_marks image.

    Args:
        n: Mark number.
        action: click, double_click, right_click, focus, toggle, select or expand.
    """
    m = marks.lookup(ctx, n)
    if m is None:
        return ToolResult(ok=False, output=f"No mark {n}. Call show_marks first.")
    before = await asyncio.to_thread(atspi.snapshot_full)
    el = atspi.get_by_id(m.element_id, before.elements) if m.element_id else None
    since = time.monotonic()
    if el is not None and action in ("click", "focus", "toggle", "select", "expand"):
        res = await asyncio.to_thread(atspi.act, el, action)
        how = res.method if res.ok else ""
        if not res.ok:
            await _click_xy(m.x, m.y, action)
            how = f"click at {m.x},{m.y}"
    else:
        await _click_xy(m.x, m.y, action)
        how = f"{action} at {m.x},{m.y}"
    change = await _verify(before, ctx, since)
    msg = f"Clicked mark {n}{' ' + repr(m.label) if m.label else ''} ({how})."
    if change:
        msg += f" Result: {change}."
    return ToolResult(ok=True, output=msg)


@tool(risk=Risk.SAFE, category="screen")
async def take_screenshot(ctx: ToolContext, save_to: str | None = None, window_only: bool = False) -> ToolResult:
    """Save a screenshot to a file (default ~/Pictures/Screenshots) and return its path.

    Args:
        save_to: File or folder to save to.
        window_only: Only the focused window.
    """
    img, _ = await asyncio.to_thread(vision.capture_scope, "window" if window_only else "screen")
    default_dir = Path(_cfg("perception.screenshot_dir", "~/Pictures/Screenshots")).expanduser()
    name = time.strftime("incanta-%Y%m%d-%H%M%S.png")
    if save_to:
        p = Path(save_to).expanduser()
        path = p / name if (p.is_dir() or save_to.endswith("/")) else p
    else:
        path = default_dir / name
    if path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
        path = path.with_suffix(".png")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        await ctx.require(Risk.MEDIUM, f"overwrite {path}", tool="take_screenshot")
    await asyncio.to_thread(img.save, path)
    return ToolResult(ok=True, output=f"Saved screenshot to {path}.", data={"path": str(path)})


@tool(risk=Risk.SAFE, category="screen")
async def wait_for_text(ctx: ToolContext, text: str, timeout: float = 15.0, gone: bool = False) -> ToolResult:
    """Wait until some text appears on screen (or disappears), e.g. "Download complete".

    Args:
        text: Text to wait for.
        timeout: Seconds to wait (max 120).
        gone: Wait for the text to disappear instead.
    """
    from rapidfuzz import fuzz

    timeout = max(1.0, min(float(timeout), 120.0))
    q = text.lower().strip()
    deadline = time.monotonic() + timeout
    ocr_ok, why = screen.ocr_available()
    interval = float(_cfg("perception.wait_interval", 0.8))

    def present() -> tuple[bool, str]:
        snap = atspi.snapshot_full(None, None, False)
        if snap.ok:
            for e in snap.elements:
                for t in (e.name, e.text or "", e.description):
                    if t and (q in t.lower() or fuzz.partial_ratio(q, t.lower()) >= 90):
                        return True, "atspi"
        if ocr_ok:
            img = screen.capture()
            words = screen.ocr_words(img) or []
            if screen.ocr_find(words, text):
                return True, "ocr"
        return False, ""

    checked_any = False
    while True:
        found, src = await asyncio.to_thread(present)
        checked_any = True
        if found != gone:
            state = "disappeared" if gone else f"appeared (via {src})"
            return ToolResult(ok=True, output=f"'{text}' {state}.")
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(interval)
    note = "" if ocr_ok else f" Only the accessibility tree was checked ({why})."
    return ToolResult(ok=False, output=f"Timed out after {timeout:.0f}s waiting for '{text}' to {'disappear' if gone else 'appear'}.{note}" if checked_any else "Couldn't check.")
