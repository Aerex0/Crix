"""Run streamed line commands in order, one at a time, as they arrive.

The stream reader submits each parsed line the moment it is complete; a single
worker task takes them off one ordered queue, so the model can keep writing
while the first click is already on its way. Every line goes through:

    safety check  ->  executor  ->  outcome (+ telemetry events)

A line that is rejected, refused or fails stops the rest of the turn: the
following lines were written for a screen that no longer exists, so the model
gets a fresh look and the reason instead.

Every acting line passes ``incanta.core.preflight.before`` first: the acting
mode (kill switch, background/drive/guide/dry run), then the safety gate.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from incanta.brain.lines import Command, Parsed, Rejected, to_screen
from incanta.core.context import ToolContext
from incanta.core.tools import ToolRegistry

log = logging.getLogger("incanta.dispatch")

_STOP = object()


@dataclass
class LineResult:
    ok: bool
    output: str = ""


@dataclass
class LineOutcome:
    index: int
    raw: str
    ok: bool
    output: str = ""
    verb: str = ""


@dataclass
class TurnReport:
    """What one streamed reply did, in order, plus how the turn ended."""

    outcomes: list[LineOutcome] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    done: str | None = None
    stop_reason: str = ""
    inspect: dict[str, int] | None = None
    said: list[str] = field(default_factory=list)
    first_dispatch_at: float | None = None
    last_input_at: float | None = None
    ran: list[tuple[Any, Any]] = field(default_factory=list)  # (Command, element it landed on) that worked

    @property
    def acted(self) -> bool:
        return self.last_input_at is not None

    @property
    def failed(self) -> bool:
        return any(not o.ok for o in self.outcomes)

    def feedback(self) -> str:
        """Compact text for the model's next turn."""
        lines = [f"{'ok' if o.ok else 'FAILED'}: {o.raw}" + (f" -> {o.output}" if o.output else "") for o in self.outcomes]
        if self.skipped:
            lines.append(f"not run (turn stopped): {len(self.skipped)} line(s)")
        return "\n".join(lines) if lines else "No commands ran."


class Executor(Protocol):
    """Performs world-changing lines. ``target`` names what a line would hit."""

    async def execute(self, cmd: Command, ctx: ToolContext) -> LineResult: ...

    def target(self, cmd: Command) -> Any: ...


# ---------------------------------------------------------------------------
# Safety
# ---------------------------------------------------------------------------


async def check_line(cmd: Command, ctx: ToolContext, target: Any = None, gate: Any = None) -> tuple[bool, str]:
    """Acting mode, then the safety gate, for one line. (ok, why not); why is "dry_run" for a preview.

    ``gate`` replaces ``safety.gate.check`` (tests); the mode check always runs.
    ``call`` and ``open`` lines run through ``REGISTRY.call``, which does the
    same check for the tool, so they are not asked about twice.
    """
    from incanta.core.preflight import Blocked, before, line_kind

    if cmd.verb in ("call", "open"):
        return True, ""
    if not cmd.mutating:
        return True, ""
    try:
        await before(ctx, line_kind(cmd.verb, cmd.args), cmd, target=target, what=cmd.describe(),
                     check=gate if callable(gate) else None)
    except Blocked as e:
        if e.simulate:
            return False, "dry_run"
        if e.layer == "mode":
            return False, e.reason
        return False, "the user declined" if "declined" in e.reason else f"refused: {e.reason or 'not allowed'}"
    return True, ""


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------


class Dispatcher:
    """One ordered queue per turn; see the module doc."""

    def __init__(self, ctx: ToolContext, executor: Executor, *, turn_id: str = "", say: Any = None,
                 gate: Any = None) -> None:
        self.ctx = ctx
        self.executor = executor
        self.turn_id = turn_id
        self.say = say
        self.gate = gate
        self.report = TurnReport()
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self._stopped = False
        self._worker = asyncio.create_task(self._run())

    @property
    def stopped(self) -> bool:
        """True once a line failed or ``done`` arrived: stop reading the stream."""
        return self._stopped

    def submit(self, item: Parsed) -> bool:
        if self._stopped:
            self.report.skipped.append(item.raw)
            return False
        if self.report.first_dispatch_at is None and isinstance(item, Command):
            self.report.first_dispatch_at = time.monotonic()
        self._queue.put_nowait(item)
        return True

    async def finish(self) -> TurnReport:
        """Wait for every submitted line to finish (or be skipped)."""
        self._queue.put_nowait(_STOP)
        await self._worker
        return self.report

    async def cancel(self) -> None:
        self._worker.cancel()
        try:
            await self._worker
        except asyncio.CancelledError:
            pass

    async def _run(self) -> None:
        while True:
            item = await self._queue.get()
            if item is _STOP:
                return
            if self._stopped:
                self.report.skipped.append(item.raw)
                continue
            if isinstance(item, Rejected):
                self._fail(item.index, item.raw, "", f"not understood: {item.reason}")
                continue
            await self._one(item)

    def _fail(self, index: int, raw: str, verb: str, why: str) -> None:
        self.report.outcomes.append(LineOutcome(index, raw, False, why, verb))
        self.report.stop_reason = why
        self._stopped = True

    async def _one(self, cmd: Command) -> None:
        self.ctx.emit("line_dispatched", t=time.monotonic(), turn_id=self.turn_id, index=cmd.index, verb=cmd.verb,
                      line=_loggable(cmd))
        if cmd.verb == "done":
            self.report.done = cmd.args.get("text", "")
            self.report.outcomes.append(LineOutcome(cmd.index, cmd.raw, True, "", "done"))
            self.report.stop_reason = "done"
            self._stopped = True
            return
        if cmd.verb == "say":
            self.report.said.append(cmd.args["text"])
            if self.say is not None:
                self.say(cmd.args["text"])
            return
        if cmd.verb == "inspect":
            self.report.inspect = dict(cmd.args)
            self.report.outcomes.append(LineOutcome(cmd.index, cmd.raw, True, "zoomed view comes with the next look", "inspect"))
            return
        if cmd.verb == "wait":
            await asyncio.sleep(cmd.args["ms"] / 1000)
            return
        await self._act(cmd)

    async def _act(self, cmd: Command) -> None:
        try:
            target = self.executor.target(cmd)
        except Exception:  # noqa: BLE001 - a missing target is the executor's problem, not safety's
            target = None
        ok, why = await check_line(cmd, self.ctx, target, self.gate)
        if why == "dry_run" or (ok and self.ctx.dry_run and cmd.verb not in ("call", "open")):
            self.report.outcomes.append(LineOutcome(cmd.index, cmd.raw, True, f"[dry-run] would run: {cmd.describe()}", cmd.verb))
            return
        if not ok:
            self._fail(cmd.index, cmd.raw, cmd.verb, why)
            return
        try:
            result = await self.executor.execute(cmd, self.ctx)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - one bad line must not kill the turn
            log.info("line %r failed: %s", cmd.raw, e)
            result = LineResult(False, f"{type(e).__name__}: {e}")
        now = time.monotonic()
        if cmd.mutating and result.ok:
            # input_posted itself comes from the layer that delivered it (input guard, element act, app API)
            self.report.last_input_at = now
        if not result.ok:
            self._fail(cmd.index, cmd.raw, cmd.verb, result.output or "failed")
            return
        self.report.ran.append((cmd, target))
        self.report.outcomes.append(LineOutcome(cmd.index, cmd.raw, True, result.output, cmd.verb))


# ---------------------------------------------------------------------------
# The real executor: elements, input backends, desktop tools
# ---------------------------------------------------------------------------


def _t(fn: Any, *a: Any) -> Any:
    return asyncio.to_thread(fn, *a)


def _loggable(cmd: Command) -> str:
    """The line as it may appear in logs: typed text into a password field is hidden."""
    role = str(getattr(cmd.args.get("element"), "role", "") or "")
    if cmd.verb == "type" and "password" in role:
        return f'type #{cmd.args.get("id")} "***"'
    return cmd.raw


def _describe_el(el: Any) -> str:
    if el is None:
        return ""
    name = (getattr(el, "name", "") or "")[:60]
    role = getattr(el, "role", "") or "element"
    return f'{role} "{name}"' if name else role


def _center(rect: Any) -> tuple[int, int] | None:
    try:
        x, y, w, h = rect
    except (TypeError, ValueError):
        return None
    return int(x + w / 2), int(y + h / 2)


OPENS_ON_ACTIVATION = frozenset({"list item", "table cell", "tree item", "icon"})


def visible_click_point(element: Any, frame: Any = None) -> tuple[int, int] | None:
    """Where to put the real pointer for ``element``: its on-screen centre, or None.

    Element rectangles are already global logical pixels (the table applies the
    window offset), so no frame scaling is needed. A missing, empty or
    off-screen rectangle gives None and the caller uses the accessibility action.
    """
    rect = getattr(element, "rect", None)
    try:
        _, _, w, h = rect
    except (TypeError, ValueError):
        return None
    center = _center(rect)
    if center is None or w <= 0 or h <= 0:
        return None
    x, y = center
    ox, oy = (getattr(frame, "origin", None) or (0, 0)) if frame is not None else (0, 0)
    scale = float(getattr(frame, "scale", 1.0) or 1.0) if frame is not None else 1.0
    width = getattr(frame, "width", None)
    height = getattr(frame, "height", None)
    right = ox + width / scale if width else float("inf")
    bottom = oy + height / scale if height else float("inf")
    if x < ox or y < oy or x >= right or y >= bottom:
        return None
    return x, y


async def wants_visible_pointer(ctx: ToolContext) -> bool:
    """Whether a press should move the real pointer and click, per ``agent.screen.visible_pointer``.

    "never" keeps every press on the accessibility action. "always" asks for a
    real pointer through the normal mode check (which may ask the user once per
    turn). "auto" shows the click only when drive mode is already allowed for
    this turn, either set by the user or escalated with their consent, so it
    never prompts and never moves the pointer in background mode.
    """
    from incanta.core.modes import ESCALATED_KEY, ActMode, current_mode
    from incanta.core.preflight import Blocked, check_mode
    from incanta.core.modes import ActionKind

    setting = str(_cfg("agent.screen.visible_pointer", "auto")).lower()
    if setting == "never":
        return False
    if setting == "auto":
        turn = str(ctx.state.get("turn_id", ""))
        return current_mode(ctx) is ActMode.DRIVE or bool(turn and ctx.state.get(ESCALATED_KEY) == turn)
    try:
        await check_mode(ctx, ActionKind.POINTER, "show the click")
    except Blocked:
        return False
    return True


def _cfg(key: str, default: Any) -> Any:
    try:
        from incanta.config import get_config

        return get_config().get(key, default)
    except Exception:  # noqa: BLE001
        return default


class DesktopExecutor:
    """Acts on the real desktop for one turn, given the frame and table the model saw."""

    def __init__(self, frame: Any = None, table: Any = None, registry: ToolRegistry | None = None,
                 input_backend: Any = None) -> None:
        from incanta.core.tools import REGISTRY

        self.frame = frame
        self.table = table
        self.registry = registry or REGISTRY
        self._input = input_backend

    @property
    def input(self) -> Any:
        if self._input is None:
            from incanta.input import get_input

            self._input = get_input()
        return self._input

    def screen_xy(self, cmd: Command, xk: str = "x", yk: str = "y") -> tuple[int, int]:
        return to_screen(self.frame, cmd.args[xk], cmd.args[yk])

    def target(self, cmd: Command) -> Any:
        """The element a line acts on; for pixel lines, the element under the point."""
        if "element" in cmd.args:
            return cmd.args["element"]
        if "x" in cmd.args and self.table is not None and hasattr(self.table, "at"):
            return self.table.at(*self.screen_xy(cmd))
        return None

    async def execute(self, cmd: Command, ctx: ToolContext) -> LineResult:
        handler = getattr(self, f"_do_{cmd.verb}", None)
        if handler is None:
            return LineResult(False, f"{cmd.verb} is not supported here")
        return await handler(cmd, ctx)

    # -- elements --------------------------------------------------------------
    async def _element(self, cmd: Command, ctx: ToolContext, action: str, text: str | None = None) -> LineResult:
        el_id = cmd.args["id"]
        try:
            from incanta.perception.elements import act  # type: ignore[import-not-found]
        except Exception:  # noqa: BLE001 - fall back to the element's rectangle
            act = None
        if act is not None:
            res = await act(ctx, el_id, action, text)
            ok = bool(getattr(res, "ok", res))
            reason = str(getattr(res, "reason", "") or "")
            if ok:
                return LineResult(True, _describe_el(cmd.args.get("element")))
            if reason == "stale_target":
                return LineResult(False, f"#{el_id} changed since you saw it (stale_target); look again")
            return LineResult(False, reason or f"could not {action} #{el_id}")
        center = _center(getattr(cmd.args.get("element"), "rect", None))
        if center is None:
            return LineResult(False, f"#{el_id} has no position to click")
        await _t(self.input.click, center[0], center[1], "left", 1)
        if text is not None:
            await _t(self.input.type_text, text)
        return LineResult(True, _describe_el(cmd.args.get("element")))

    async def _do_press(self, cmd: Command, ctx: ToolContext) -> LineResult:
        element = cmd.args.get("element")
        point = visible_click_point(element, self.frame) if element is not None else None
        if point is not None and await wants_visible_pointer(ctx):
            # Same re-check as the accessibility path, so a list that moved
            # since the model looked cannot turn this click into another item.
            stale = await self._stale(ctx, cmd.args["id"])
            if stale:
                return LineResult(False, stale)
            clicks = 2 if getattr(element, "role", "") in OPENS_ON_ACTIVATION else 1
            await _t(self.input.click, point[0], point[1], "left", clicks)
            return LineResult(True, _describe_el(element))
        return await self._element(cmd, ctx, "press")

    async def _stale(self, ctx: ToolContext, el_id: int) -> str:
        """Why element ``el_id`` no longer matches the table, or "" when it still does."""
        try:
            from incanta.perception.elements import act  # type: ignore[import-not-found]
        except Exception:  # noqa: BLE001 - no helper: nothing to re-check against
            return ""
        res = await act(ctx, el_id, "check")
        if getattr(res, "ok", res):
            return ""
        return f"#{el_id} changed since you saw it (stale_target); look again"

    async def _do_focus(self, cmd: Command, ctx: ToolContext) -> LineResult:
        return await self._element(cmd, ctx, "focus")

    async def _do_type(self, cmd: Command, ctx: ToolContext) -> LineResult:
        if "id" in cmd.args:
            # Replace the field's contents: inserting at the caret merged a typed
            # path with the one already in a location bar.
            return await self._element(cmd, ctx, "set", cmd.args["text"])
        await _t(self.input.type_text, cmd.args["text"])
        return LineResult(True, f"typed {len(cmd.args['text'])} characters")

    # -- pointer and keys --------------------------------------------------------
    async def _do_click(self, cmd: Command, ctx: ToolContext) -> LineResult:
        x, y = self.screen_xy(cmd)
        await _t(self.input.click, x, y, cmd.args["button"], cmd.args["count"])
        hit = _describe_el(self.target(cmd))
        return LineResult(True, f"on {hit}" if hit else "")

    async def _do_drag(self, cmd: Command, ctx: ToolContext) -> LineResult:
        x1, y1 = self.screen_xy(cmd, "x1", "y1")
        x2, y2 = self.screen_xy(cmd, "x2", "y2")
        await _t(self.input.drag, x1, y1, x2, y2)
        return LineResult(True)

    async def _do_scroll(self, cmd: Command, ctx: ToolContext) -> LineResult:
        if "x" in cmd.args:
            await _t(self.input.move, *self.screen_xy(cmd))
        await _t(self.input.scroll, cmd.args["direction"], cmd.args["amount"])
        return LineResult(True)

    async def _do_key(self, cmd: Command, ctx: ToolContext) -> LineResult:
        from incanta.input.keys import InputError, lookup, split_combo, split_sequence

        combos = split_sequence(cmd.args["combo"])
        try:
            for c in combos:  # validate all before pressing any
                for part in split_combo(c):
                    lookup(part)
        except InputError as e:
            return LineResult(False, str(e))
        for c in combos:
            await _t(self.input.key, c)
        return LineResult(True)

    # -- tools -------------------------------------------------------------------
    async def _do_open(self, cmd: Command, ctx: ToolContext) -> LineResult:
        target = cmd.args["target"]
        if cmd.args.get("url"):
            url = target if "://" in target else f"https://{target}"
            name, args = "open_url", {"url": url}
        else:
            name, args = "open_app", {"name": target}
        if name not in self.registry:
            return LineResult(False, f"{name} is not available")
        res = await self.registry.call(name, args, ctx)
        return LineResult(res.ok, res.output[:300])

    async def _do_call(self, cmd: Command, ctx: ToolContext) -> LineResult:
        return await call_tool(self.registry, cmd, ctx)


async def call_tool(registry: ToolRegistry, cmd: Command, ctx: ToolContext) -> LineResult:
    """Run ``call TOOL ...`` through the registry, with the agent's argument repair."""
    from incanta.brain.agent import parse_arguments

    name = cmd.args["tool"]
    spec = registry.get(name)
    if spec is None or not spec.llm_visible:
        return LineResult(False, f"there is no tool named {name}")
    args = dict(cmd.args.get("args") or {})
    positional = list(cmd.args.get("positional") or [])
    if positional:
        props = list(spec.parameters.get("properties", {}))
        required = list(spec.parameters.get("required", []))
        order = required + [p for p in props if p not in required]
        free = [p for p in order if p not in args]
        if len(positional) > len(free):
            if len(free) == 1:  # call open_app visual studio code
                positional = [" ".join(positional)]
            else:
                return LineResult(False, f"{name} takes {', '.join(order)}; use key=value")
        args.update(zip(free, positional))
    clean, error = parse_arguments(args, spec)
    if error is not None:
        return LineResult(False, f"bad arguments for {name}: {error}")
    res = await registry.call(name, clean or {}, ctx)
    out = res.output.replace("\n", " ")[:300]
    return LineResult(res.ok, out)
