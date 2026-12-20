"""App maps (saved UI paths) and per-app notes.

Also teaches the deterministic router a few note phrases ("in Thunderbird,
always sign as Suyash", "show my Thunderbird notes"), so they never need a
model call.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from incanta.core.events import BUS, Event
from incanta.core.tools import Risk, ToolContext, ToolResult, tool
from incanta.memory import app_notes
from incanta.skills import appmaps

log = logging.getLogger("incanta.tools.appmaps")


def _app_or_focused(app: str | None) -> str | None:
    return (app or "").strip() or appmaps.focused_app()


# ---------------------------------------------------------------------------
# App maps
# ---------------------------------------------------------------------------


@tool(risk=Risk.SAFE, category="skills")
async def list_app_maps(ctx: ToolContext, app: str | None = None) -> ToolResult:
    """List the UI paths Incanta has learned, for one app or all apps.

    Args:
        app: Window class or app name, e.g. "thunderbird". Empty lists every app.
    """
    if app:
        lines = [f"- {e.id}: {e.intent} ({len(e.steps)} steps, {e.stats.get('ok', 0)} ok)"
                 + (" [disabled after failures]" if e.disabled else "")
                 for m in appmaps._maps_for(app) for e in m.entries]
        return ToolResult(ok=True, output="\n".join(lines) or f"No saved paths for {app}.")
    maps = appmaps.list_maps()
    if not maps:
        return ToolResult(ok=True, output="No saved paths yet.")
    return ToolResult(ok=True, output="\n".join(f"- {m.app}: {len(m.entries)} paths" for m in maps))


@tool(risk=Risk.SAFE, category="skills")
async def show_app_map(ctx: ToolContext, app: str, entry: str) -> ToolResult:
    """Show the steps of one saved path.

    Args:
        app: Window class or app name.
        entry: The path's id or request, e.g. "search for {query}".
    """
    hit = appmaps.find_entry(entry, app)
    if not hit:
        return ToolResult(ok=False, output=f"No saved path '{entry}' for {app}.")
    m, e = hit
    plan = appmaps.ReplayPlan(m.app, e, {}, 1.0)
    return ToolResult(ok=True, output=plan.describe(), data=e.to_dict())


@tool(risk=Risk.LOW, category="skills", confirm="Forget saved path {entry} in {app}")
async def forget_app_map(ctx: ToolContext, app: str, entry: str | None = None) -> ToolResult:
    """Forget one saved path, or every saved path for an app.

    Args:
        app: Window class or app name.
        entry: The path's id or request. Empty forgets the whole app map.
    """
    if not entry:
        await ctx.require(Risk.MEDIUM, f"Forget every saved path for {app}", tool="forget_app_map")
    n = appmaps.forget(app, entry or None)
    return ToolResult(ok=bool(n), output=f"Forgot {n} saved path{'s' if n != 1 else ''}." if n else "Nothing to forget.")


@tool(risk=Risk.LOW, category="screen", confirm="Replay the saved path for {request!r}")
async def replay_app_map(ctx: ToolContext, request: str, app: str | None = None,
                         slots: dict[str, Any] | None = None) -> ToolResult:
    """Do a UI task the fast way by replaying a path learned earlier in this app (no screen reading needed).

    Every step is re-checked on screen; if anything differs it stops and tells you what is left.

    Args:
        request: What the user asked, e.g. "search for train times", or a saved path's id.
        app: Window class; empty uses the focused window.
        slots: Values for the path's {slots}, e.g. {"query": "train times"}, when request is an id.
    """
    app = _app_or_focused(app)
    if not app:
        return ToolResult(ok=False, output="I can't tell which app is focused.")
    plan = appmaps.match_plan(request, app)
    if plan is None:
        hit = appmaps.find_entry(request, app)
        if hit:
            m, e = hit
            values = {k: str(v) for k, v in (slots or {}).items()}
            missing = [s for s in e.slots if s not in values]
            if missing:
                return ToolResult(ok=False, output=f"That path needs values for: {', '.join(missing)}.")
            plan = appmaps.ReplayPlan(m.app, e, values, 1.0)
    if plan is None:
        return ToolResult(ok=False, output=f"No saved path in {app} matches that. Do it step by step instead.")
    out = await appmaps.replay(ctx, plan)
    if out.ok:
        return ToolResult(ok=True, output=out.summary(), data={"elapsed_ms": out.elapsed_ms, "id": plan.entry.id})
    ctx.state["appmap_handoff"] = {"plan": plan, "executed": out.executed}
    return ToolResult(ok=False, output=out.handoff(), data={"failed_at": out.failed_at, "reason": out.reason})


@tool(risk=Risk.SAFE, category="skills")
async def teach_app_path(ctx: ToolContext, request: str, app: str | None = None) -> ToolResult:
    """Teach by doing: watch the user do a task in the focused app and save it as a path for this request.

    Args:
        request: The request that should trigger it later, with an example value, e.g. "search for cats".
        app: Window class; empty uses the focused window.
    """
    from incanta.skills.macros import TEACHER

    try:
        TEACHER.start(request, _app_or_focused(app))
    except LookupError as e:
        return ToolResult(ok=False, output=str(e))
    return ToolResult(ok=True, output="Watching. Do it once, then say 'done teaching'.")


@tool(risk=Risk.SAFE, category="skills")
async def finish_teaching(ctx: ToolContext, save: bool = True) -> ToolResult:
    """Stop watching a demonstration and save it as a path (or discard it).

    Args:
        save: False to discard the demonstration.
    """
    from incanta.skills.macros import TEACHER

    if not TEACHER.active:
        return ToolResult(ok=False, output="I wasn't watching.")
    entry = await TEACHER.finish(save=save)
    if not save:
        return ToolResult(ok=True, output="Discarded.")
    if entry is None:
        return ToolResult(ok=False, output="I couldn't save that one: nothing usable was seen, or it touched a password field.")
    return ToolResult(ok=True, output=f"Learned '{entry.intent}' with {len(entry.steps)} steps.")


# ---------------------------------------------------------------------------
# Per-app notes
# ---------------------------------------------------------------------------


@tool(risk=Risk.SAFE, category="memory")
async def add_app_note(ctx: ToolContext, app: str, note: str) -> ToolResult:
    """Remember a preference that applies only in one app, e.g. "sign emails as Suyash" for Thunderbird.

    Args:
        app: App name or window class, e.g. "thunderbird".
        note: One short line in the user's words.
    """
    note = _restore_case(note)
    try:
        stored, lines = app_notes.get_notes().add(app, note)
    except app_notes.AppNoteError as e:
        return ToolResult(ok=False, output=f"I didn't save that: {e}.")
    return ToolResult(ok=True, output=f"Noted for {stored}. That's {len(lines)} note{'s' if len(lines) != 1 else ''} there.")


@tool(risk=Risk.SAFE, category="memory")
async def list_app_notes(ctx: ToolContext, app: str | None = None) -> ToolResult:
    """List per-app notes, for one app or all.

    Args:
        app: App name; empty lists every app's notes.
    """
    notes = app_notes.get_notes()
    if app:
        hit = notes.for_app(app)
        if not hit:
            return ToolResult(ok=True, output=f"No notes for {app}.")
        stored, lines = hit
        return ToolResult(ok=True, output=f"{stored}: " + "; ".join(f"{i}. {n}" for i, n in enumerate(lines, 1)))
    everything = notes.all()
    if not everything:
        return ToolResult(ok=True, output="No app notes yet.")
    return ToolResult(ok=True, output="\n".join(f"{a}: " + "; ".join(ls) for a, ls in everything.items()))


@tool(risk=Risk.LOW, category="memory", confirm="Remove notes for {app}")
async def remove_app_note(ctx: ToolContext, app: str, which: str | None = None) -> ToolResult:
    """Remove one per-app note (by number or words in it), or all notes for that app.

    Args:
        app: App name.
        which: Note number ("2") or words from it; empty removes all notes for the app.
    """
    hit = app_notes.get_notes().remove(app, which)
    if not hit:
        return ToolResult(ok=False, output=f"No matching notes for {app}.")
    stored, removed = hit
    return ToolResult(ok=True, output=f"Removed {len(removed)} note{'s' if len(removed) != 1 else ''} for {stored}.")


# ---------------------------------------------------------------------------
# Router phrases
# ---------------------------------------------------------------------------

# The router lower-cases what it matches; the last final transcript gives the note its case back.
_LAST_TRANSCRIPT: list[str] = [""]


def _on_transcript(ev: Event) -> None:
    if ev.data.get("final") and isinstance(ev.data.get("text"), str):
        _LAST_TRANSCRIPT[0] = ev.data["text"]


def _restore_case(note: str) -> str:
    source = _LAST_TRANSCRIPT[0]
    if note and source:
        m = re.search(re.escape(note), source, re.IGNORECASE)
        if m:
            note = m.group(0)
    return note[:1].upper() + note[1:] if note else note


def _register_router_rules() -> None:
    try:
        from incanta.brain import router
    except ImportError:
        return
    if getattr(router, "_app_notes_rules", False) or not hasattr(router, "rule"):
        return

    def build(m: re.Match[str]) -> Any:
        phrase = app_notes.parse_note_phrase(m.group(0))
        if phrase is None:
            return None
        if phrase.action == "add":
            return router.RouterHit("add_app_note", {"app": phrase.app, "note": phrase.note}, "Noted.")
        if phrase.action == "remove":
            return router.RouterHit("remove_app_note", {"app": phrase.app}, "Removed.")
        return router.RouterHit("list_app_notes", {"app": phrase.app} if phrase.app else {}, "")

    router.rule(
        r"(?:remember|note)(?: that)? (?:in|for) .+",
        r"(?:add (?:an? )?)?(?:app )?note for .+",
        r"when(?:ever)? (?:i'?m |i am )?(?:in|using) .+",
        r"in [a-z][\w.+\- ]{0,40}?,? (?:always|never|by default|i (?:like|prefer|want|usually)|my (?:name|signature|email|username) is|sign) .+",
        r"(?:what are|show|list|read)(?: me)? .*notes.*",
        r"(?:forget|remove|delete|clear) (?:all )?(?:my |the )?.*notes.*",
    )(build)
    router._app_notes_rules = True  # type: ignore[attr-defined]


BUS.subscribe(_on_transcript, {"transcript"})
_register_router_rules()
