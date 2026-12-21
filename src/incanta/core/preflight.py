"""The one check every action passes before it touches the desktop.

Tool calls (``REGISTRY.call``), streamed screen-mode lines (``brain.dispatch``),
the element tools and app map replay all come through :func:`before`:

1. the acting mode (``core.modes.authorize``): kill switch / takeover first,
   then whether the mode allows this kind of action, with the once-per-turn
   offer to drive when background mode can't do it;
2. the safety gate (``safety.gate``): looks at what is pressed or typed and
   where, and allows, asks or refuses.

Both raise :class:`Blocked` (a ``PermissionDenied``) when the action must not
run. A dry-run refusal sets ``simulate`` so the caller can describe the step
instead of reporting an error.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from incanta.core.modes import ActionKind, SHOWING, authorize, classify_tool
from incanta.core.tools import PermissionDenied, Risk

if TYPE_CHECKING:
    from incanta.core.context import ToolContext
    from incanta.core.tools import ToolSpec

log = logging.getLogger("incanta.preflight")

Check = Callable[..., Any]

# Tools that look up their element first and run ``before`` on it themselves,
# so the gate sees the real target. REGISTRY.call leaves them to it.
SELF_CHECKED = frozenset({"press_element", "type_into_element", "focus_element"})


class Blocked(PermissionDenied):
    """The mode or the gate said no."""

    def __init__(self, reason: str, *, simulate: bool = False, layer: str = "mode") -> None:
        super().__init__(reason)
        self.reason = reason
        self.simulate = simulate
        self.layer = layer


# Screen-mode line verbs -> what they do to the desktop.
_LINE_KINDS = {
    "press": ActionKind.ELEMENT, "focus": ActionKind.ELEMENT,
    "click": ActionKind.POINTER, "double": ActionKind.POINTER, "drag": ActionKind.POINTER,
    "scroll": ActionKind.POINTER, "key": ActionKind.KEYS, "open": ActionKind.API, "call": ActionKind.API,
    "point": ActionKind.POINT, "circle": ActionKind.DRAW, "arrow": ActionKind.DRAW, "highlight": ActionKind.DRAW,
}


def line_kind(verb: str, args: dict[str, Any] | None = None) -> ActionKind:
    """The action kind of a line or app map step (``type`` depends on having an element)."""
    if verb in ("type", "set"):
        return ActionKind.ELEMENT if (args or {}).get("id") is not None else ActionKind.KEYS
    if verb == "keys":
        return ActionKind.KEYS
    return _LINE_KINDS.get(verb, ActionKind.READ if verb in ("say", "done", "wait", "inspect") else ActionKind.POINTER)


async def check_mode(ctx: "ToolContext", kind: ActionKind, what: str = "") -> None:
    verdict = await authorize(ctx, kind, what=what)
    if not verdict:
        if not verdict.simulate:
            ctx.emit("safety", decision="deny", reason=verdict.reason, rule="mode")
        raise Blocked(verdict.reason, simulate=verdict.simulate, layer="mode")


async def check_gate(ctx: "ToolContext", action: Any, *, target: Any = None, table: Any = None,
                     check: Check | None = None,
                     on_level: Callable[[Any], Awaitable[None]] | None = None) -> Any:
    """Run the safety gate on ``action``; return its verdict or raise :class:`Blocked`.

    ``check`` replaces ``gate.check`` (tests). ``on_level`` handles verdicts that
    only reflect a risk level (rule ``level``, allow or confirm), so tool calls
    keep the session's usual confirm-once behaviour at the tool's own risk.
    """
    from incanta.safety import gate

    fn = check or gate.check
    try:
        verdict = fn(action, ctx, target, table=table) if check is None else fn(action, ctx, target)
        if hasattr(verdict, "__await__"):
            verdict = await verdict
    except PermissionDenied:
        raise
    except Exception as e:  # noqa: BLE001 - a broken gate blocks, it never lets things through
        log.exception("safety gate failed")
        raise Blocked(f"safety check failed: {e}", layer="gate") from e
    decision = str(getattr(verdict, "decision", "") or "allow").lower()
    if decision not in ("allow", "confirm", "deny"):
        decision = "deny" if "deny" in decision else "confirm" if "confirm" in decision else "allow"
    if decision != "deny" and getattr(verdict, "rule", "") == "level" and on_level is not None:
        await on_level(verdict)
        return verdict
    if not hasattr(verdict, "denied"):
        verdict = gate.Verdict(decision, str(getattr(verdict, "reason", "") or ""),  # type: ignore[arg-type]
                               int(getattr(verdict, "risk", Risk.MEDIUM) or Risk.MEDIUM), str(getattr(verdict, "rule", "")))
    try:
        await gate.enforce(verdict, ctx, step=action if isinstance(action, gate.UIStep) else None, target=target)
    except Blocked:
        raise
    except PermissionDenied as e:
        raise Blocked(str(e), layer="gate") from e
    return verdict


async def before(ctx: "ToolContext", kind: ActionKind | str, action: Any, *, target: Any = None, table: Any = None,
                 what: str = "", check: Check | None = None,
                 on_level: Callable[[Any], Awaitable[None]] | None = None) -> Any:
    """Mode, then gate. Returns the gate verdict (None for reads); raises :class:`Blocked`."""
    kind = ActionKind(kind)
    await check_mode(ctx, kind, what)
    if kind in SHOWING:
        return None
    return await check_gate(ctx, action, target=target, table=table, check=check, on_level=on_level)


async def before_tool(ctx: "ToolContext", spec: "ToolSpec", args: dict[str, Any], describe: str) -> None:
    """The hook in ``REGISTRY.call``."""
    from incanta.safety.gate import ToolCall

    kind = classify_tool(spec.name, spec.category, int(spec.risk))
    if spec.name in SELF_CHECKED:
        await check_mode(ctx, kind, describe)
        return
    if kind in SHOWING and int(spec.risk) <= int(Risk.SAFE):
        await check_mode(ctx, kind, describe)
        return

    async def level(_verdict: Any) -> None:
        await ctx.require(spec.risk, describe, tool=spec.name)

    await before(ctx, kind, ToolCall(spec.name, args), what=describe, on_level=level)


__all__ = ["Blocked", "SELF_CHECKED", "before", "before_tool", "check_gate", "check_mode", "line_kind"]
