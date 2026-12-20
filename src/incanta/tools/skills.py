"""Skills, macros (teach mode) and routines."""

from __future__ import annotations

from typing import Any

from incanta.core.tools import Risk, ToolContext, ToolResult, tool
from incanta.skills import macros, routines
from incanta.skills.loader import get_library


@tool(risk=Risk.SAFE, category="skills")
async def run_skill(ctx: ToolContext, name: str, args: dict[str, Any] | None = None) -> ToolResult:
    """Load a skill (a saved playbook) and return its step-by-step plan. Then carry out the plan with your tools.

    Args:
        name: Skill name from the skills list, e.g. "focus-mode".
        args: Optional skill arguments, e.g. {"minutes": 50}.
    """
    if isinstance(args, str):
        import json

        try:
            args = json.loads(args) if args.strip() else {}
        except ValueError:
            args = {"input": args}
    lib = get_library()
    text = lib.instructions(name, args or {})
    skill = lib.get(name)
    ctx.state["active_skill"] = skill.name if skill else name
    if skill and skill.tools:
        ctx.state["skill_tools"] = list(skill.tools)
    ctx.emit("plan", steps=[ln.strip() for ln in text.split("\n\n", 1)[-1].splitlines() if ln.strip()][:20],
             skill=skill.name if skill else name)
    return ToolResult(ok=True, output=text, data={"skill": skill.name if skill else name, "plan": True})


@tool(risk=Risk.SAFE, category="skills")
async def list_skills(ctx: ToolContext) -> str:
    """List available skills (saved playbooks) and macros."""
    lib = get_library(reload=True)
    lines = [f"- {s.name}: {s.description}" for s in lib.skills.values()]
    ms = macros.list_macros()
    if ms:
        lines.append("Macros: " + ", ".join(m.name for m in ms))
    return "\n".join(lines) or "No skills installed."


@tool(risk=Risk.SAFE, category="skills")
async def start_recording(ctx: ToolContext, name: str) -> str:
    """Teach mode: start recording the actions you perform so they can be replayed later as a macro.

    Args:
        name: Name for the macro, e.g. "standup setup".
    """
    macros.RECORDER.start(name)
    return f"Recording '{name}'. Do the steps, then say 'stop recording'."


@tool(risk=Risk.SAFE, category="skills")
async def stop_recording(ctx: ToolContext, save: bool = True, description: str = "") -> str:
    """Stop teach mode and save the recorded actions as a macro.

    Args:
        save: False to discard the recording.
        description: Optional one-line description.
    """
    if not macros.RECORDER.active:
        return "I wasn't recording."
    m = macros.RECORDER.stop(save=save, description=description)
    if m is None or not save:
        return "Recording discarded."
    if not m.steps:
        return "Nothing was recorded, so I didn't save a macro."
    return f"Saved macro '{m.name}' with {len(m.steps)} steps. Say 'play {m.name}' to run it."


@tool(risk=Risk.SAFE, category="skills")
async def play_macro(ctx: ToolContext, name: str, speed: float = 1.0) -> ToolResult:
    """Replay a recorded macro exactly. Asks once for permission if any step needs it.

    Args:
        name: Macro name.
        speed: Replay speed multiplier for pauses between steps (2 = twice as fast, 0 = no pauses).
    """
    m = macros.load_macro(name)
    ok, log_lines = await macros.play(m, ctx, speed=speed)
    head = f"Macro '{m.name}' {'done' if ok else 'stopped'} ({len(log_lines)}/{len(m.steps)} steps)."
    return ToolResult(ok=ok, output=head + "\n" + "\n".join(log_lines))


@tool(risk=Risk.SAFE, category="skills")
async def list_macros(ctx: ToolContext) -> str:
    """List recorded macros."""
    ms = macros.list_macros()
    if not ms:
        return "No macros yet. Say 'start recording <name>' to teach me one."
    return "\n".join(f"- {m.name}: {len(m.steps)} steps" + (f" - {m.description}" if m.description else "") for m in ms)


@tool(risk=Risk.MEDIUM, category="skills", confirm="Schedule routine '{name}' ({schedule}): {prompt}")
async def add_routine(ctx: ToolContext, name: str, schedule: str, prompt: str) -> str:
    """Schedule a recurring task that Incanta runs by itself (e.g. a morning briefing every weekday at 9).

    Args:
        name: Short name, e.g. "morning briefing".
        schedule: "every weekday at 9:00", "every 30 minutes", "every monday at 18:00", "at 17:30", or cron.
        prompt: What to do each time, as you'd say it, e.g. "run the morning-briefing skill".
    """
    r = await routines.add(name, schedule, prompt)
    return f"Scheduled: {routines.describe(r)}"


@tool(risk=Risk.SAFE, category="skills")
async def list_routines(ctx: ToolContext) -> str:
    """List scheduled routines."""
    items = routines.load()
    return "\n".join(routines.describe(r) for r in items) if items else "No routines scheduled."


@tool(risk=Risk.LOW, category="skills")
async def remove_routine(ctx: ToolContext, name: str) -> str:
    """Delete a scheduled routine.

    Args:
        name: Its name or id, or "all".
    """
    hit = routines.remove(name)
    return ("Removed: " + ", ".join(r.name for r in hit)) if hit else f"No routine matches '{name}'."
