"""Teach mode: record tool calls as a macro, replay them deterministically.

    start_recording("standup")    # every successful registry tool call is captured
    ...user drives Incanta by voice...
    stop_recording(save=True)     # → <data_dir>/macros/standup.yaml
    play_macro("standup")         # replays via REGISTRY.call, confirmed once (max risk)

Recording listens on the BUS (``tool_call`` / ``tool_result``), so it captures
calls from every runtime (voice, chat, MCP) without touching the agent loop.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

from incanta.config import get_config
from incanta.core.events import BUS, Event, EventBus

log = logging.getLogger("incanta.macros")

# Tools that are never recorded (meta tools, recall, pure reads that don't change anything).
SKIP_TOOLS = {
    "start_recording", "stop_recording", "play_macro", "list_macros", "delete_macro",
    "run_skill", "list_skills", "remember", "recall", "forget",
    "add_routine", "list_routines", "remove_routine",
    "list_reminders", "web_search", "fetch_page",
    "list_app_maps", "show_app_map", "forget_app_map", "teach_app_path", "finish_teaching",
}
SKIP_CATEGORIES = {"memory"}


@dataclass
class Step:
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    delay: float = 0.0  # seconds to wait before this step

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"tool": self.tool, "args": self.args}
        if self.delay >= 0.05:
            d["delay"] = round(self.delay, 2)
        return d


@dataclass
class Macro:
    name: str
    steps: list[Step]
    description: str = ""
    created: float = field(default_factory=time.time)

    def to_yaml(self) -> str:
        return yaml.safe_dump({
            "name": self.name, "description": self.description, "created": int(self.created),
            "steps": [s.to_dict() for s in self.steps],
        }, sort_keys=False, allow_unicode=True)

    @classmethod
    def from_yaml(cls, text: str) -> "Macro":
        d = yaml.safe_load(text) or {}
        steps = [Step(s["tool"], dict(s.get("args") or {}), float(s.get("delay", 0))) for s in d.get("steps", [])]
        return cls(str(d.get("name", "")), steps, str(d.get("description", "")), float(d.get("created", 0) or 0))


def macros_dir() -> Path:
    p = Path(get_config().get("skills.macros_dir", get_config().data_dir / "macros")).expanduser()
    p.mkdir(parents=True, exist_ok=True)
    return p


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "macro"


class Recorder:
    def __init__(self, bus: EventBus = BUS) -> None:
        self.bus = bus
        self.name: str | None = None
        self.steps: list[Step] = []
        self._pending: list[tuple[str, dict[str, Any], float]] = []
        self._unsub: Callable[[], None] | None = None
        self._last = 0.0
        self.paused = 0  # >0 while a macro is replaying

    @property
    def active(self) -> bool:
        return self.name is not None

    def start(self, name: str) -> None:
        self.stop_listening()
        self.name, self.steps, self._pending = name, [], []
        self._last = time.monotonic()
        self._unsub = self.bus.subscribe(self._on_event, {"tool_call", "tool_result"})

    def stop_listening(self) -> None:
        if self._unsub:
            self._unsub()
        self._unsub = None

    def _skip(self, tool: str) -> bool:
        if tool in SKIP_TOOLS:
            return True
        from incanta.core.tools import REGISTRY

        spec = REGISTRY.get(tool)
        return spec is not None and spec.category in SKIP_CATEGORIES

    def _on_event(self, ev: Event) -> None:
        if not self.active or self.paused:
            return
        name = ev.data.get("name", "")
        if ev.kind == "tool_call":
            self._pending.append((name, dict(ev.data.get("args") or {}), time.monotonic()))
            return
        # tool_result: pair with the oldest pending call of the same tool
        for i, (pname, args, started) in enumerate(self._pending):
            if pname == name:
                del self._pending[i]
                if ev.data.get("ok") and not self._skip(name):
                    delay = max(0.0, started - self._last) if self.steps else 0.0
                    self.steps.append(Step(name, args, min(delay, float(get_config().get("skills.macro_max_delay", 3.0)))))
                    self._last = time.monotonic()
                break

    def stop(self, save: bool = True, description: str = "") -> Macro | None:
        name, steps = self.name, self.steps
        self.stop_listening()
        self.name, self.steps, self._pending = None, [], []
        if not name:
            return None
        macro = Macro(name, steps, description)
        if save and steps:
            save_macro(macro)
        return macro


RECORDER = Recorder()


def save_macro(m: Macro) -> Path:
    path = macros_dir() / f"{_slug(m.name)}.yaml"
    path.write_text(m.to_yaml(), encoding="utf-8")
    return path


def load_macro(name: str) -> Macro:
    path = macros_dir() / f"{_slug(name)}.yaml"
    if not path.exists():
        from rapidfuzz import process

        names = [p.stem for p in macros_dir().glob("*.yaml")]
        best = process.extractOne(_slug(name), names, score_cutoff=75)
        if not best:
            raise LookupError(f"No macro named '{name}'. Known: {', '.join(names) or 'none'}.")
        path = macros_dir() / f"{best[0]}.yaml"
    return Macro.from_yaml(path.read_text(encoding="utf-8"))


def list_macros() -> list[Macro]:
    out = []
    for p in sorted(macros_dir().glob("*.yaml")):
        try:
            out.append(Macro.from_yaml(p.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            log.warning("bad macro file %s", p)
    return out


def delete_macro(name: str) -> bool:
    path = macros_dir() / f"{_slug(name)}.yaml"
    if path.exists():
        path.unlink()
        return True
    return False


def describe_step(s: Step) -> str:
    args = ", ".join(f"{k}={v!r}" for k, v in s.args.items())
    return f"{s.tool}({args})"


async def play(macro: Macro, ctx: Any, *, speed: float = 1.0, stop_on_error: bool = True) -> tuple[bool, list[str]]:
    """Replay a macro. Confirms once for the riskiest step, then runs every step."""
    from incanta.core.context import ToolContext
    from incanta.core.tools import REGISTRY, PermissionDenied, Risk

    missing = [s.tool for s in macro.steps if s.tool not in REGISTRY]
    if missing:
        return False, [f"Macro uses tools that are not available: {', '.join(sorted(set(missing)))}."]
    risk = max((REGISTRY.get(s.tool).risk for s in macro.steps), default=Risk.SAFE)  # type: ignore[union-attr]
    if risk > Risk.SAFE:
        listing = "; ".join(describe_step(s) for s in macro.steps[:12])
        more = f" (+{len(macro.steps) - 12} more)" if len(macro.steps) > 12 else ""
        await ctx.require(risk, f"Run macro '{macro.name}': {listing}{more}", tool="play_macro")

    async def approved(prompt: str, r: int) -> bool:
        return True

    child = ToolContext(confirm_fn=approved, say_fn=ctx.say_fn, bus=ctx.bus, mode=ctx.mode, dry_run=ctx.dry_run,
                        origin="macro", state=ctx.state, audit_path=ctx.audit_path)
    log_lines: list[str] = []
    RECORDER.paused += 1
    try:
        for i, s in enumerate(macro.steps, 1):
            if s.delay and speed > 0:
                await asyncio.sleep(s.delay / speed)
            res = await REGISTRY.call(s.tool, s.args, child)
            log_lines.append(f"{i}. {s.tool}: {'ok' if res.ok else 'FAILED'} {res.output[:120]}")
            if not res.ok and stop_on_error:
                return False, log_lines
    except PermissionDenied:
        raise
    finally:
        RECORDER.paused -= 1
    return True, log_lines


# ---------------------------------------------------------------------------
# Teach by doing: the user demonstrates a task, it becomes an app map entry
# ---------------------------------------------------------------------------
#
# Macros above record Incanta's own tool calls. A demonstration records what
# the *user* does with mouse and keyboard, through accessibility events, and
# saves it as element locators (``incanta.skills.appmaps``), so it replays on
# any screen size and survives a moved window.
#
# Event feed: the AT-SPI helper's ``watch`` mode prints one JSON object per line
# (exposed in the venv as an async iterator of dicts):
#
#   {"kind": "press",  "t": 12.5, "app": "thunderbird", "role": "push button", "name": "Send",
#    "rect": [x, y, w, h], "ancestors": ["tool bar:Compose", "dialog:Write"], "states": [...]}
#                                       (ancestors are "role:name", nearest first)
#   {"kind": "focus",  ...element fields...}             object:state-changed:focused
#   {"kind": "text",   ...element fields..., "text": "full field text after the change"}
#   {"kind": "key",    "app": "...", "keys": "ctrl+Return"}   combos, Return, Escape, Tab only
#   {"kind": "window", "app": "..."}                     window:activate
#
# press = an AT-SPI action invoked or mouse:button released over an element;
# plain typing arrives as "text" events, never as keys, so nothing typed into a
# password field is ever seen (the helper drops those events, and so do we).

DEMO_KINDS = {"press", "focus", "text", "key", "window"}
_DEDUPE_S = 0.08


@dataclass
class DemoElement:
    """Element-like view of an event's source, enough for an app map locator."""

    role: str
    name: str
    rect: tuple[int, int, int, int] | None = None
    path: tuple[str, ...] = ()          # "role:name" ancestors, outermost first, then itself
    states: frozenset[str] = frozenset()
    app: str = ""
    value: str | None = None
    id: int = 0

    @classmethod
    def from_event(cls, ev: dict[str, Any]) -> "DemoElement":
        rect = ev.get("rect")
        anc = [str(a) for a in (ev.get("ancestors") or []) if isinstance(a, str)]
        role, name = str(ev.get("role") or ""), str(ev.get("name") or "")
        return cls(role, name, tuple(int(v) for v in rect) if isinstance(rect, (list, tuple)) and len(rect) == 4 else None,
                   tuple(reversed(anc)) + (f"{role}:{name}",), frozenset(str(s).lower() for s in ev.get("states") or ()),
                   str(ev.get("app") or ""))

    def same_as(self, other: "DemoElement | None") -> bool:
        return other is not None and (self.role, self.name, self.rect, self.path) == (other.role, other.name, other.rect, other.path)


def _secret(ev: dict[str, Any]) -> bool:
    role = str(ev.get("role") or "").lower()
    states = {str(s).lower() for s in ev.get("states") or ()}
    return "password" in role or "protected" in states or "password" in states


class DemoWatcher:
    """Turns a stream of accessibility events into app map steps.

    Typing into one field is coalesced into a single ``type`` step with the
    field's final text; presses and key combos become their own steps. Events
    from other apps (including Incanta's own overlay) are ignored. Anything
    from a password field poisons the demo: it is never saved.
    """

    def __init__(self, intent: str, app: str | None = None) -> None:
        self.intent = intent
        self.app = app
        self.steps: list[Any] = []
        self.unsafe = False
        self._typing: tuple[DemoElement, str] | None = None
        self._last_press: tuple[DemoElement, float] | None = None

    def _flush(self) -> None:
        from incanta.skills.appmaps import ExecutedStep

        if self._typing and self._typing[1]:
            el, text = self._typing
            self.steps.append(ExecutedStep("type", element=el, text=text))
        self._typing = None

    def feed(self, ev: dict[str, Any]) -> None:
        from incanta.skills.appmaps import ExecutedStep, same_app

        kind = ev.get("kind")
        if kind not in DEMO_KINDS:
            return
        app = str(ev.get("app") or "")
        if self.app is None and app and kind != "window":
            self.app = app
        if app and self.app and not same_app(app, self.app):
            return
        if _secret(ev):
            self.unsafe = True
            self._typing = None
            return
        if kind == "window":
            return
        if kind == "key":
            keys = str(ev.get("keys") or "").strip()
            if keys:
                self._flush()
                self.steps.append(ExecutedStep("keys", keys=keys))
            return
        el = DemoElement.from_event(ev)
        if kind == "text":
            if self._typing and not el.same_as(self._typing[0]):
                self._flush()
            self._typing = (el, str(ev.get("text") or ""))
            return
        if kind == "press":
            t = float(ev.get("t") or time.monotonic())
            if self._last_press and el.same_as(self._last_press[0]) and t - self._last_press[1] < _DEDUPE_S:
                return
            self._flush()
            self._last_press = (el, t)
            self.steps.append(ExecutedStep("press", element=el))

    def finish(self) -> list[Any]:
        self._flush()
        return list(self.steps)

    def save(self) -> Any:
        """Store the demo as an app map entry; None when it was unsafe or empty."""
        from incanta.skills.appmaps import record_success

        steps = self.finish()
        if self.unsafe or not steps or not self.app:
            return None
        return record_success(self.intent, self.app, steps)

    async def run(self, events: Any, stop: asyncio.Event | None = None) -> None:
        """Consume an async iterator of event dicts until it ends or ``stop`` is set."""
        async for ev in events:
            if stop is not None and stop.is_set():
                break
            if isinstance(ev, dict):
                self.feed(ev)


def default_event_feed() -> Any:
    """The AT-SPI helper's event stream, or raise LookupError when this build has none."""
    try:
        from incanta.perception import atspi

        watch = getattr(atspi, "watch_events", None)
    except ImportError:
        watch = None
    if watch is None:
        raise LookupError("Watching what you do needs the accessibility event feed, which this build doesn't have yet.")
    return watch()


class Teacher:
    """One running demonstration at a time (``teach`` → user acts → ``finish``)."""

    def __init__(self) -> None:
        self.watcher: DemoWatcher | None = None
        self._task: asyncio.Task[None] | None = None
        self._stop: asyncio.Event | None = None

    @property
    def active(self) -> bool:
        return self.watcher is not None

    def start(self, intent: str, app: str | None = None, events: Any = None) -> DemoWatcher:
        self.cancel()
        feed = events if events is not None else default_event_feed()
        self.watcher = DemoWatcher(intent, app)
        self._stop = asyncio.Event()
        self._task = asyncio.get_running_loop().create_task(self.watcher.run(feed, self._stop))
        return self.watcher

    async def finish(self, save: bool = True) -> Any:
        watcher, task = self.watcher, self._task
        if self._stop:
            self._stop.set()
        if task and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 - feed errors end the demo
                pass
        self.watcher, self._task, self._stop = None, None, None
        if watcher is None or not save:
            return None
        return watcher.save()

    def cancel(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
        self.watcher, self._task, self._stop = None, None, None


TEACHER = Teacher()
