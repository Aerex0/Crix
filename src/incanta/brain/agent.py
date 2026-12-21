"""The agent loop: LLM ⇄ tools, streaming speakable sentences.

    agent = IncantaAgent(ctx)
    async for sentence in agent.run_turn("open firefox and search for flights"):
        speak(sentence)
    agent.interrupt()   # from another task: "stop"
    agent.reset()       # forget the conversation

Per turn: router fast path → system prompt → stream the model's reply → run
any tool calls (with JSON repair and schema checks) → feed results (and
screenshots, for vision models) back → repeat until the model answers in
plain text or ``agent.max_steps`` is reached.

UI tasks run in screen mode instead (``use_screen``): each step shows the
model the newest frame and element table, and the model answers with one
command per line (``brain/lines.py``). Every line is dispatched the moment its
newline arrives, so the first action runs while the model is still writing.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from incanta.brain import grounding
from incanta.config import get_config
from incanta.core.context import ToolContext
from incanta.core.tools import REGISTRY, ToolRegistry, ToolResult, ToolSpec

log = logging.getLogger("incanta.agent")

_END = object()

# ---------------------------------------------------------------------------
# Speech chunking
# ---------------------------------------------------------------------------

_THINK = re.compile(r"<think>.*?</think>", re.S)
_SENTENCE_END = re.compile(r"(?<=[.!?…])[\"')\]]*\s+|\n+")
_TOOLISH = re.compile(r"<tool_call>|\[TOOL_CALLS\]|```|^\s*[\[{]")


def clean_for_speech(text: str) -> str:
    """Strip markdown and other things a TTS engine would read out literally."""
    text = _THINK.sub("", text)
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"!?\[([^\]]+)\]\([^)]+\)", r"\1", text)      # links → label
    text = re.sub(r"^\s{0,3}(?:#{1,6}|[-*+•]|\d+[.)])\s+", "", text, flags=re.M)
    text = re.sub(r"(\*\*|__|\*|_)(\S(?:.*?\S)?)\1", r"\2", text)
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


class SentenceSplitter:
    """Feed streamed text; get back whole sentences ready to speak."""

    def __init__(self, min_chars: int = 12) -> None:
        self.raw = ""
        self.done = 0          # chars of visible text already emitted
        self.min_chars = min_chars
        self.muted = False     # set when the text looks like a textual tool call

    def _visible(self) -> str:
        text = _THINK.sub("", self.raw)
        cut = text.find("<think>")
        return text if cut < 0 else text[:cut]

    def feed(self, delta: str) -> list[str]:
        self.raw += delta
        visible = self._visible()
        if _TOOLISH.search(visible):
            self.muted = True
        if self.muted:
            return []
        out: list[str] = []
        pending = visible[self.done:]
        last = 0
        for m in _SENTENCE_END.finditer(pending):
            piece = pending[last:m.end()]
            if len(piece.strip()) >= self.min_chars or "\n" in m.group(0):
                out.append(piece)
                last = m.end()
        self.done += last
        return [s for s in (clean_for_speech(p) for p in out) if s]

    def flush(self) -> str:
        if self.muted:
            return ""
        rest = self._visible()[self.done:]
        self.done += len(rest)
        return clean_for_speech(rest)


# ---------------------------------------------------------------------------
# Tool-call parsing and repair
# ---------------------------------------------------------------------------


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str = ""
    extra: dict[str, Any] = field(default_factory=dict)  # provider fields to echo back (e.g. thought signatures)


def _loads_lenient(raw: str) -> Any:
    """json.loads, then common repairs: fences, prose around {...}, single quotes, trailing commas."""
    raw = raw.strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw)
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        text = text[start:end + 1]
    text = re.sub(r",\s*([}\]])", r"\1", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    try:
        py = re.sub(r"\btrue\b", "True", re.sub(r"\bfalse\b", "False", re.sub(r"\bnull\b", "None", text)))
        return ast.literal_eval(py)
    except (ValueError, SyntaxError):
        raise ValueError(f"not valid JSON: {raw[:120]!r}") from None


def _coerce(value: Any, schema: dict[str, Any]) -> Any:
    """Coerce a value to a JSON-schema type. Raises ValueError if impossible."""
    typ = schema.get("type")
    if "anyOf" in schema:
        for sub in schema["anyOf"]:
            try:
                return _coerce(value, sub)
            except ValueError:
                continue
        raise ValueError("does not match any allowed type")
    if typ == "integer":
        if isinstance(value, bool):
            raise ValueError("expected an integer")
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str) and re.fullmatch(r"\s*-?\d+(?:\.0+)?\s*%?\s*", value):
            return int(float(value.strip().rstrip("%")))
        if not isinstance(value, int):
            raise ValueError("expected an integer")
    elif typ == "number":
        if isinstance(value, str):
            try:
                return float(value.strip().rstrip("%"))
            except ValueError:
                raise ValueError("expected a number") from None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("expected a number")
    elif typ == "boolean":
        if isinstance(value, str) and value.lower() in {"true", "false", "yes", "no", "1", "0"}:
            return value.lower() in {"true", "yes", "1"}
        if not isinstance(value, bool):
            raise ValueError("expected true or false")
    elif typ == "string":
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            value = str(value)
        if not isinstance(value, str):
            raise ValueError("expected a string")
    elif typ == "array":
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                value = [value]
        if not isinstance(value, list):
            value = [value]
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"must be one of {schema['enum']}")
    return value


def parse_arguments(raw: Any, spec: ToolSpec) -> tuple[dict[str, Any] | None, str | None]:
    """Return (args, None) or (None, error message for the model)."""
    if raw in (None, "", "null"):
        args: Any = {}
    elif isinstance(raw, dict):
        args = raw
    else:
        try:
            args = _loads_lenient(str(raw))
            if isinstance(args, str):  # double-encoded
                args = _loads_lenient(args)
        except ValueError as e:
            return None, str(e)
    if not isinstance(args, dict):
        return None, "arguments must be a JSON object"
    props: dict[str, Any] = spec.parameters.get("properties", {})
    errors: list[str] = []
    clean: dict[str, Any] = {}
    for key, value in args.items():
        if key not in props:
            continue  # models invent extra args; dropping them is harmless
        if value is None and key not in spec.parameters.get("required", []):
            continue
        try:
            clean[key] = _coerce(value, props[key])
        except ValueError as e:
            errors.append(f"'{key}' {e}")
    for req in spec.parameters.get("required", []):
        if req not in clean and not any(e.startswith(f"'{req}'") for e in errors):
            errors.append(f"missing required '{req}'")
    return (None, "; ".join(errors)) if errors else (clean, None)


_TEXT_CALL_PATTERNS = [
    re.compile(r"<tool_call>\s*(.*?)\s*(?:</tool_call>|$)", re.S),
    re.compile(r"\[TOOL_CALLS\]\s*(\[.*\])", re.S),
    re.compile(r"```(?:json|tool_call)?\s*(\{.*?\})\s*```", re.S),
    re.compile(r"^\s*(\{.*\})\s*$", re.S),
]


def extract_text_tool_calls(content: str, registry: ToolRegistry) -> tuple[list[ToolCall], str]:
    """Find tool calls a model wrote as text instead of using the API."""
    calls: list[ToolCall] = []
    remaining = content
    for pattern in _TEXT_CALL_PATTERNS:
        for m in pattern.finditer(content):
            try:
                data = _loads_lenient(m.group(1))
            except ValueError:
                continue
            for item in data if isinstance(data, list) else [data]:
                if not isinstance(item, dict):
                    continue
                name = item.get("name") or (item.get("function") or {}).get("name")
                args = item.get("arguments", item.get("parameters", item.get("args", {})))
                if name in registry:
                    calls.append(ToolCall(f"call_{uuid.uuid4().hex[:8]}", name, args if isinstance(args, str) else json.dumps(args)))
                    remaining = remaining.replace(m.group(0), " ")
        if calls:
            break
    return calls, _THINK.sub("", remaining).strip()


# ---------------------------------------------------------------------------
# History helpers
# ---------------------------------------------------------------------------


def _msg_tokens(msg: dict[str, Any]) -> int:
    content = msg.get("content")
    n = 4
    if isinstance(content, str):
        n += len(content) // 4
    elif isinstance(content, list):
        for part in content:
            n += 1000 if part.get("type") == "image_url" else len(str(part.get("text", ""))) // 4
    for tc in msg.get("tool_calls") or []:
        n += len(json.dumps(tc)) // 4
    return n


def _is_turn_start(msg: dict[str, Any]) -> bool:
    return msg.get("role") == "user" and isinstance(msg.get("content"), str)


def _png_data_url(data: bytes) -> str:
    mime = "image/jpeg" if data[:3] == b"\xff\xd8\xff" else "image/png"
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


_UI_TOOL = re.compile(r"^(click|double_click|right_click|press|type|key|scroll|drag|paste|set_text|select)")
_VERIFY_HINT = "\n(UI action sent. Verify on screen before reporting success.)"


# ---------------------------------------------------------------------------
# Screen mode choice
# ---------------------------------------------------------------------------

_SCREEN_CUES = re.compile(
    r"\b(?:click|tap|double[- ]click|right[- ]click|scroll|drag|button|checkbox|check box|dropdown|drop-down|"
    r"text ?box|field|form|menu|tab|dialog|popup|pop-up|on (?:the )?screen|this (?:page|window|app|tab)|"
    r"in (?:the )?(?:browser|app|window)|fill (?:in|out)|type (?:in|into)|select (?:the|an?)\b|toggle the|"
    r"reply to|compose|send (?:a )?message|settings (?:page|app)|sign in|log in)\b",
    re.I,
)
# Questions about the screen ("what's on screen?") want a look and an answer, not actions.
_NOT_SCREEN = re.compile(
    r"^\s*(?:what|what's|whats|who|why|how|where|is|are|does|do i|describe|read|explain)\b|"
    r"\b(?:what time|remind me|timer|alarm|volume|brightness|weather|calculate)\b",
    re.I,
)

USE_SCREEN_SCHEMA = {
    "type": "function",
    "function": {
        "name": "use_screen",
        "description": "Operate the focused app's UI directly (click, type, press elements) for the given task. "
                       "Use for anything only doable in an app's window; prefer other tools when one fits.",
        "parameters": {
            "type": "object",
            "properties": {"task": {"type": "string", "description": "What to do in the UI, in one sentence."}},
            "required": ["task"],
        },
    },
}


# Tool categories that mean the request is about an app's UI; use_screen is offered only then.
MAX_DONE_DOUBTS = 2   # times a "done" is sent back before it is accepted anyway
UI_CATEGORIES = frozenset({"screen", "input"})


def use_screen(task: str) -> bool:
    """True when the request is about working an app's UI rather than calling a tool.

    Deliberately conservative: anything else goes to tool calling, where the
    model can still switch with the ``use_screen`` tool.
    """
    return bool(_SCREEN_CUES.search(task)) and not _NOT_SCREEN.search(task)


def _replayable(ran: list[tuple[Any, Any]], table: Any) -> list[Any] | None:
    """The lines that ran, as app map steps; None when one of them can't be replayed
    through the element layer (a drag, a scroll, a tool call, a click on nothing)."""
    from incanta.skills.appmaps import ExecutedStep, executed_from_command

    out: list[Any] = []
    for cmd, target in ran:
        if cmd.verb in ("click", "double") and table is not None and getattr(target, "id", None) is not None:
            out.append(ExecutedStep("press", element=target, table=table))
            continue
        step = executed_from_command(cmd, table) if cmd.verb not in ("click", "double", "open", "call") else None
        if step is None:
            return None
        out.append(step)
    return out


# ---------------------------------------------------------------------------
# Agent
# ---------------------------------------------------------------------------


class IncantaAgent:
    def __init__(self, ctx: ToolContext, registry: ToolRegistry = REGISTRY, llm: Any = None, *, use_router: bool = True) -> None:
        cfg = get_config()
        self.ctx = ctx
        self.registry = registry
        from incanta.brain.toolselect import ToolSelector  # also registers load_tools

        self.tool_selector = ToolSelector(registry)
        self._llm = llm
        self._screen_llm: Any = None
        self.use_router = use_router and bool(cfg.get("agent.router", True))
        self.max_steps = int(cfg.get("agent.max_steps", 25))
        self.history_tokens = int(cfg.get("agent.history_tokens", 16000))
        self.max_tool_output = int(cfg.get("agent.max_tool_output", 4000))
        self.stream_replies = bool(cfg.get("agent.stream", True))
        self.progress_after = float(cfg.get("agent.progress_after", 12.0))
        self.screen_mode = str(cfg.get("agent.screen.mode", "auto")).lower()   # auto | always | never
        self.screen_max_steps = int(cfg.get("agent.screen.max_steps", 15))
        self.screen_history = int(cfg.get("agent.screen.history", 3))
        # Overridable for tests and other front ends: observe(ctx, zoom) and executor(frame, table).
        self.observe: Any = None
        self._say: Any = None
        self.executor_factory: Any = None
        self.history: list[dict[str, Any]] = []
        self._task: asyncio.Task[None] | None = None
        self._vision: dict[str, bool] = {}
        self._last_said = 0.0
        self._learner = self._attach_learner()

    def _attach_learner(self) -> Any:
        """Learn which channel (system tool, app API, elements, pixels) works per app and request."""
        try:
            from incanta.brain.channels import ChannelLearner, active_app

            return ChannelLearner(self.ctx.bus, app_fn=lambda: active_app(self.ctx), registry=self.registry).attach()
        except Exception as e:  # noqa: BLE001
            log.debug("channel learner unavailable: %s", e)
            return None

    async def _note_focus(self) -> None:
        """Record the focused app for this turn (prompt snippets, channel learning)."""
        try:
            from incanta.skills.appmaps import focused_app

            app = await asyncio.to_thread(focused_app)
        except Exception:  # noqa: BLE001
            app = None
        if app:
            self.ctx.state["active_app"] = app

    # -- public API ---------------------------------------------------------
    @property
    def llm(self) -> Any:
        if self._llm is None:
            from incanta.brain.llm import get_llm

            self._llm = get_llm("main")
        return self._llm

    @property
    def screen_llm(self) -> Any:
        """The model for screen mode: ``[llm.screen]`` when configured, else the main model.

        Screen mode needs a fast model that can see; the main model is often a
        free text-only one, so the two can differ.
        """
        if self._screen_llm is None:
            if get_config().section("llm.screen"):
                from incanta.brain.llm import get_llm

                self._screen_llm = get_llm("screen")
            else:
                self._screen_llm = self.llm
        return self._screen_llm

    @property
    def busy(self) -> bool:
        return self._task is not None and not self._task.done()

    def interrupt(self) -> None:
        """Cancel the running turn (speech, LLM call and tool) right away."""
        try:
            from incanta.core.confirm import BROKER

            BROKER.cancel_all()
        except Exception:  # noqa: BLE001
            pass
        if self._task is not None and not self._task.done():
            self._task.cancel()

    def reset(self) -> None:
        """Forget the conversation."""
        self.interrupt()
        self.history.clear()

    async def run_turn(self, text: str, images: list[bytes] | None = None) -> AsyncIterator[str]:
        """Handle one user utterance; yield whole sentences to speak as they stream."""
        if self.busy:
            self.interrupt()
            await asyncio.sleep(0)
        queue: asyncio.Queue[Any] = asyncio.Queue()
        task = asyncio.create_task(self._produce(text, images or [], queue))
        self._task = task
        spoken = False
        try:
            while True:
                item = await queue.get()
                if item is _END:
                    break
                if not spoken:
                    self.ctx.emit("state", state="speaking")
                    spoken = True
                yield item
        finally:
            if not task.done():
                task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 - already reported
                pass
            if self._task is task:
                self._task = None
            self.ctx.emit("state", state="idle")

    # -- turn producer ------------------------------------------------------
    async def _produce(self, text: str, images: list[bytes], queue: asyncio.Queue[Any]) -> None:
        said: list[str] = []

        def say(chunk: str) -> None:
            said.append(chunk)
            self._last_said = time.monotonic()
            self.ctx.emit("reply", text=chunk, final=False)
            queue.put_nowait(chunk)

        self._say = say
        if self._learner is not None:
            self._learner.intent = text
        try:
            self.ctx.emit("state", state="thinking")
            scope = await self._app_scope(text, images)
            if not (await self._fast_path(text, images, say, scope)):
                if self._wants_screen(text, images, scope):
                    await self._focus_scope(scope)
                    replay = await self._try_app_map(text, say)
                    if replay is not True:
                        await self._screen_turn(text, say, replay)
                else:
                    await self._loop(text, images, say)
        except asyncio.CancelledError:
            self._repair_after_interrupt()
            self.ctx.emit("reply", text="", final=True, interrupted=True)
            raise
        except Exception as e:  # noqa: BLE001
            from incanta.brain.llm import AllModelsFailed

            if isinstance(e, AllModelsFailed):
                log.warning("no model answered: %s", "; ".join(f"{k}: {m[:80]}" for k, m in e.errors))
            else:
                log.exception("turn failed")
            self.ctx.emit("error", message=f"{type(e).__name__}: {e}")
            say(self._error_reply(e))
        finally:
            if said:
                self.ctx.emit("reply", text=" ".join(said), final=True)
            queue.put_nowait(_END)

    @staticmethod
    def _error_reply(e: Exception) -> str:
        from incanta.brain.llm import AllModelsFailed

        if isinstance(e, AllModelsFailed):
            if any("429" in m or "RateLimit" in m for _, m in e.errors):
                return "The free models are rate limited right now. Try again in a minute."
            return "I can't reach a language model right now. Run incanta doctor to check the setup."
        return "Sorry, something went wrong on my side."

    async def _app_scope(self, text: str, images: list[bytes]) -> Any:
        """The open window this request is about (named or focused), looked up once per turn."""
        self.ctx.state.pop("app_scope", None)
        if images or self.screen_mode == "never":
            return None
        from incanta.brain.appscope import desktop_entry_app_id, find_scope

        def lookup() -> Any:
            from incanta.desktop import get_desktop

            return find_scope(text, get_desktop().list_windows(), desktop_entry_app_id)

        try:
            scope = await asyncio.to_thread(lookup)
        except Exception as e:  # noqa: BLE001 - no window list on this desktop: behave as before
            log.debug("app scope unavailable: %s", e)
            return None
        if scope is not None:
            self.ctx.state["app_scope"] = scope
        return scope

    async def _fast_path(self, text: str, images: list[bytes], say: Any, scope: Any = None) -> bool:
        if not self.use_router or images:
            return False
        from incanta.brain.appscope import is_installed_app, skips_fast_path

        if skips_fast_path(scope, text, is_installed_app):
            return False
        from incanta.brain.router import match

        hit = match(text, self.registry)
        if hit is None:
            return False
        if hit.interrupt:
            say(hit.reply or "Okay.")
            return True
        self.ctx.emit("state", state="acting")
        result = await self.registry.call(hit.tool, hit.args, self.ctx)
        if not result.ok and not result.output.startswith("Cancelled"):
            log.info("router hit %s failed (%s); asking the LLM", hit.tool, result.output)
            return False
        reply = clean_for_speech(result.output) or hit.reply or "Done."
        if result.output.startswith("Cancelled"):
            reply = "Okay, I won't."
        self.history.append({"role": "user", "content": text})
        self.history.append({"role": "assistant", "content": reply})
        say(reply)
        return True

    async def _loop(self, text: str, images: list[bytes], say: Any) -> None:
        from incanta.brain.prompt import build_system_prompt

        await self._note_focus()
        extra = self._channel_hint(text)
        scope = self.ctx.state.get("app_scope")
        if scope is not None:
            extra = f"{extra}\n{scope.hint()}" if extra else scope.hint()
        system = await asyncio.to_thread(build_system_prompt, self.ctx, extra=extra)
        self.history.append({"role": "user", "content": text})
        if images:
            await self._attach_images(images, "The user shared this image.", from_screen=False)
        from incanta.brain.toolselect import match_categories

        self.tool_selector.begin_turn(text, self.ctx)
        ui_words = bool(match_categories(text, set(UI_CATEGORIES))) or scope is not None
        if scope is not None:
            picked = set(self.ctx.state.get("tool_categories") or ())
            self.ctx.state["tool_categories"] = picked | (UI_CATEGORIES & self.tool_selector.categories())
        self._last_said = time.monotonic()
        nudged = False
        for step in range(self.max_steps):
            self.ctx.emit("state", state="thinking")
            tools = self.tool_selector.schemas(self.ctx)  # recomputed: load_tools can add categories
            if self.screen_mode != "never" and (ui_words or self.tool_selector.active(self.ctx) & UI_CATEGORIES):
                tools = [*tools, USE_SCREEN_SCHEMA]  # ~100 tokens: only when the request is about a UI
            messages = [{"role": "system", "content": system}, *self._trimmed()]
            content, calls, extra = await self._complete(messages, tools, say)
            muted = bool(extra.pop("_muted", False))
            if not calls and content:
                calls, content = self._text_calls(content)
                if not calls and muted:
                    # Looked like JSON while streaming, but it is a plain answer.
                    tail = clean_for_speech(content)
                    if tail:
                        say(tail)
            self.history.append(self._assistant_message(content, calls, extra))
            if not calls:
                if not content.strip():
                    say("Done.")
                return
            if step == 0 and content.strip():
                self.ctx.emit("plan", steps=[clean_for_speech(content)])
            self.ctx.emit("state", state="acting")
            pending_images = await self._run_calls(calls)
            if pending_images:
                await self._attach_images(pending_images, "Screenshot from the last tool call:")
            if step >= 1 and not nudged and time.monotonic() - self._last_said > self.progress_after:
                say("Still working on it.")
                nudged = True
        say(f"I stopped after {self.max_steps} steps. Tell me if you want me to keep going.")

    # -- screen mode --------------------------------------------------------
    def _wants_screen(self, text: str, images: list[bytes], scope: Any = None) -> bool:
        if self.screen_mode == "never" or images:
            return False
        # A named or focused app means "work in that window": look and click,
        # instead of letting the tool-calling model reach for other tools.
        return self.screen_mode == "always" or scope is not None or use_screen(text)

    async def _focus_scope(self, scope: Any) -> None:
        """Bring a named app's window forward, so screen mode looks at it and not at the terminal."""
        if scope is None or getattr(scope, "why", "") != "named":
            return
        result = await self.registry.call("focus_window", {"query": scope.app_id}, self.ctx)
        if not result.ok:
            log.info("could not focus %s: %s", scope.app_id, result.output)

    def _channel_hint(self, text: str) -> str:
        try:
            from incanta.brain.channels import channel_hint

            return channel_hint(text, self.ctx, registry=self.registry)
        except Exception:  # noqa: BLE001
            return ""

    async def _try_app_map(self, text: str, say: Any) -> Any:
        """Replay a saved path for this request: True when it finished the task,
        a failed outcome to hand to the planner, or None when no path fits."""
        try:
            from incanta.skills import appmaps

            outcome = await appmaps.try_replay(self.ctx, text)
        except Exception as e:  # noqa: BLE001 - a broken map never blocks the planner
            log.info("app map replay failed: %s", e)
            return None
        if outcome is None:
            return None
        if not outcome.ok:
            log.info("%s", outcome.summary())
            return outcome
        reply = "Done."
        self.history.append({"role": "user", "content": text})
        self.history.append({"role": "assistant", "content": reply})
        say(reply)
        return True

    async def _screen_turn(self, text: str, say: Any, replay: Any = None) -> None:
        """A whole user request handled in screen mode; history keeps a short summary."""
        self.history.append({"role": "user", "content": text})
        summary, _ = await self._screen_task(text, say, final=True, replay=replay)
        self.history.append({"role": "assistant", "content": summary})

    async def _screen_task(self, task: str, say: Any, *, final: bool = False, replay: Any = None) -> tuple[str, bool]:
        """Observe, stream lines, dispatch, settle; repeat until ``done`` or the step cap.

        ``replay`` is an app map replay that stopped part way: the model is told
        what was already done, and the finished task heals the map.
        Returns (summary, finished). With ``final`` the summary is also spoken.
        """
        from incanta.brain.observe import observe

        observe_fn = self.observe or observe
        turn_id = str(self.ctx.state.get("turn_id") or uuid.uuid4().hex[:12])
        steps: list[tuple[str, str]] = []      # (lines the model wrote, what happened)
        feedback = replay.handoff() if replay is not None else ""
        done_steps: list[Any] | None = list(getattr(replay, "executed", []) or [])
        app = ""
        zoom: tuple[int, int, int, int] | None = None
        empty = 0
        doubts = 0
        for step in range(self.screen_max_steps):
            self.ctx.emit("state", state="thinking")
            obs = await observe_fn(self.ctx, zoom)
            messages = await self._screen_messages(task, obs, steps, feedback)
            report, reply, stats = await self._screen_step(messages, obs, turn_id, step, say)
            log.info("screen step %d: ttft %s ms, %d line(s), stop=%r", step, stats.ttft_ms, len(report.outcomes), report.stop_reason)
            app = app or str(getattr(obs.table, "app", "") or "")
            if done_steps is not None:
                more = _replayable(report.ran, obs.table)
                done_steps = None if more is None else done_steps + more
            if report.done is not None and report.acted and doubts < MAX_DONE_DOUBTS:
                doubt = await self._doubt_done(report, observe_fn)
                if doubt:
                    doubts += 1
                    feedback = report.feedback() + "\n" + doubt
                    steps.append((reply.text.strip(), feedback))
                    continue
            if report.done is not None:
                summary = grounding.strip_cwd(report.done or "Done.")
                if not report.failed:
                    self._remember_path(task, app, done_steps, replay)
                if final:
                    say(summary)
                return summary, True
            if not report.outcomes and not report.skipped:
                prose = " ".join(reply.prose).strip()
                if prose:  # the model answered in words: that is the reply
                    if final:
                        say(clean_for_speech(prose))
                    return prose, True
                empty += 1
                if empty >= 2:
                    break
                feedback = "Your reply had no command lines. Answer with command lines only."
                continue
            empty = 0
            feedback = report.feedback()
            zoom = _zoom_box(report.inspect)
            if report.acted:
                self.ctx.emit("state", state="acting")
                feedback += await self._settle_note(report, turn_id)
            steps.append((reply.text.strip(), feedback))
        summary = f"I stopped after {self.screen_max_steps} screen steps without finishing."
        if final:
            say(summary)
        return summary, False

    def _remember_path(self, task: str, app: str, steps: list[Any] | None, replay: Any) -> None:
        """A finished screen task becomes a saved path, so next time it replays with no model call."""
        if not steps or not app:
            return
        try:
            from incanta.skills import appmaps

            appmaps.record_success(task, app, steps, heal=getattr(replay, "plan", None), bus=self.ctx.bus)
        except Exception as e:  # noqa: BLE001
            log.info("could not save the path: %s", e)

    async def _screen_step(self, messages: list[dict[str, Any]], obs: Any, turn_id: str, step: int, say: Any) -> tuple[Any, Any, Any]:
        """Stream one reply; each complete line goes straight to the dispatcher."""
        from incanta.brain.dispatch import DesktopExecutor, Dispatcher
        from incanta.brain.lines import LineParser
        from incanta.brain.llm import StreamStats

        factory = self.executor_factory or (lambda frame, table: DesktopExecutor(frame, table, self.registry))
        parser = LineParser(elements=obs.table, bounds=obs.bounds,
                            tools={t.name for t in self.registry.all(llm_only=True)})
        dispatcher = Dispatcher(self.ctx, factory(obs.frame, obs.table), turn_id=turn_id, say=say)
        stats = StreamStats()
        stream = _text_stream(self.screen_llm, messages, stats)
        first = True
        try:
            async for delta in stream:
                if first:
                    first = False
                    self.ctx.emit("llm_first_token", t=stats.first_token_at or time.monotonic(), turn_id=turn_id, step=step,
                                  ttft_ms=stats.ttft_ms, model=stats.target)
                for item in parser.feed(delta):
                    dispatcher.submit(item)
                if dispatcher.stopped:
                    break  # done or a failed line: the rest was written for another screen
            else:
                for item in parser.flush():
                    dispatcher.submit(item)
        except BaseException:
            await dispatcher.cancel()
            raise
        finally:
            await stream.aclose()
        report = await dispatcher.finish()
        return report, parser, stats

    async def _screen_messages(self, task: str, obs: Any, steps: list[tuple[str, str]], feedback: str) -> list[dict[str, Any]]:
        from incanta.brain.prompt import build_screen_prompt

        frame = getattr(obs, "frame", None)
        llm = self.screen_llm
        see = frame is not None and await self._can_see(getattr(llm, "provider", ""), getattr(llm, "model", ""))
        see = see and await self._share_ok(llm)
        msgs: list[dict[str, Any]] = [{"role": "system", "content": build_screen_prompt(self.ctx, image=see, table=obs.table is not None)}]
        for lines, result in steps[-self.screen_history:]:
            msgs.append({"role": "assistant", "content": lines or "(no lines)"})
            msgs.append({"role": "user", "content": f"Result:\n{result}"})
        parts = [f"Task: {task}"]
        if feedback:
            parts.append(f"Result of your last lines:\n{feedback}")
        if obs.table is not None:
            title = getattr(obs.table, "window_title", "") or ""
            app = getattr(obs.table, "app", "") or ""
            parts.append(f"Window: {title} ({app})".replace(" ()", ""))
            parts.append("Elements:\n" + obs.table.render(max_items=80))
        if frame is not None and see:
            parts.append(f"Screenshot: {frame.width}x{frame.height} pixels.")
        elif frame is not None and obs.table is None:
            described = await self._describe(frame.jpeg)
            if described:
                parts.append("Screen (described): " + described)
        content: Any = "\n\n".join(parts)
        if frame is not None and see:
            images = [frame.jpeg] + ([obs.zoom] if obs.zoom else [])
            content = [{"type": "text", "text": content}] + [
                {"type": "image_url", "image_url": {"url": _png_data_url(img)}} for img in images
            ]
        msgs.append({"role": "user", "content": content})
        return msgs

    async def _doubt_done(self, report: Any, observe_fn: Any) -> str:
        """Why a ``done`` written after actions should not be believed yet, or ""."""
        from incanta.brain.observe import settle

        changed, waited, how = await settle(self.ctx, report.last_input_at or time.monotonic())
        if changed is False and how != "none":
            return f"You said done, but the screen did not change after your last action (waited {waited} ms)."
        obs = await observe_fn(self.ctx, None)
        table = getattr(obs, "table", None)
        if table is None:
            return ""
        title = getattr(table, "window_title", "") or ""
        return grounding.contradiction(report.done or "", title, grounding.table_names(table)) or ""

    async def _settle_note(self, report: Any, turn_id: str) -> str:
        from incanta.brain.observe import settle

        changed, waited, how = await settle(self.ctx, report.last_input_at or time.monotonic())
        if changed:  # screen_reacted comes from the frame ring or the settle wait
            return ""
        if changed is False:
            return f"\nThe screen did not change after your last action (waited {waited} ms)."
        return ""

    # -- model call ---------------------------------------------------------
    async def _complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], say: Any) -> tuple[str, list[ToolCall], dict[str, Any]]:
        """One model call. Streams speech via ``say``; returns (content, tool calls, extra fields)."""
        if not self.stream_replies:
            resp = await self.llm.chat(messages, tools=tools or None)
            msg = resp.choices[0].message
            calls = [
                ToolCall(tc.id or f"call_{uuid.uuid4().hex[:8]}", tc.function.name, tc.function.arguments or "", dict(getattr(tc, "model_extra", None) or {}))
                for tc in (msg.tool_calls or [])
            ]
            extra = {k: v for k, v in (getattr(msg, "model_extra", None) or {}).items() if k == "reasoning_content" and v}
            return msg.content or "", calls, extra

        splitter = SentenceSplitter()
        content = ""
        reasoning = ""
        slots: dict[int, dict[str, Any]] = {}
        first = True
        async for chunk in self.llm.stream(messages, tools=tools or None):
            if first:
                first = False
                self.ctx.emit("llm_first_token", t=time.monotonic(), turn_id=self.ctx.state.get("turn_id"),
                              model=getattr(self.llm, "model", ""))
            if not getattr(chunk, "choices", None):
                continue
            delta = chunk.choices[0].delta
            if delta is None:
                continue
            if delta.content:
                content += delta.content
                for sentence in splitter.feed(delta.content):
                    say(sentence)
            rc = (getattr(delta, "model_extra", None) or {}).get("reasoning_content")
            if rc:
                reasoning += rc
            for tc in delta.tool_calls or []:
                self._accumulate(slots, tc)
        tail = splitter.flush()
        if tail:
            say(tail)
        calls = [
            ToolCall(s["id"] or f"call_{uuid.uuid4().hex[:8]}", s["name"], s["args"], s["extra"])
            for _, s in sorted(slots.items())
            if s["name"]
        ]
        extra: dict[str, Any] = {"_muted": splitter.muted}
        if reasoning:
            extra["reasoning_content"] = reasoning
        return content, calls, extra

    @staticmethod
    def _accumulate(slots: dict[int, dict[str, Any]], tc: Any) -> None:
        idx = tc.index if getattr(tc, "index", None) is not None else len(slots)
        if getattr(tc, "id", None) and idx in slots and slots[idx]["id"] and slots[idx]["id"] != tc.id:
            idx = max(slots) + 1  # provider reused index 0 for a new call
        slot = slots.setdefault(idx, {"id": "", "name": "", "args": "", "extra": {}})
        if tc.id:
            slot["id"] = tc.id
        fn = tc.function
        if fn is not None:
            if fn.name and fn.name != slot["name"]:
                slot["name"] += fn.name
            if fn.arguments:
                args = fn.arguments if isinstance(fn.arguments, str) else json.dumps(fn.arguments)
                slot["args"] += args
        for k, v in (getattr(tc, "model_extra", None) or {}).items():
            if v is not None and k not in {"index"}:
                slot["extra"][k] = v

    def _text_calls(self, content: str) -> tuple[list[ToolCall], str]:
        calls, rest = extract_text_tool_calls(content, self.registry)
        if calls:
            log.info("model wrote %d tool call(s) as text; executing them", len(calls))
        return calls, rest if calls else content

    @staticmethod
    def _assistant_message(content: str, calls: list[ToolCall], extra: dict[str, Any]) -> dict[str, Any]:
        msg: dict[str, Any] = {"role": "assistant", "content": content or None}
        if calls:
            msg["tool_calls"] = [
                {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": _safe_args_json(c.arguments)}, **c.extra}
                for c in calls
            ]
        if extra.get("reasoning_content"):
            msg["reasoning_content"] = extra["reasoning_content"]
        if msg["content"] is None and not calls:
            msg["content"] = ""
        return msg

    # -- tools --------------------------------------------------------------
    async def _run_calls(self, calls: list[ToolCall]) -> list[bytes]:
        images: list[bytes] = []
        for call in calls:
            result = await self._run_one(call)
            if result.image:
                images.append(result.image)
            self.history.append({"role": "tool", "tool_call_id": call.id, "content": self._result_text(call, result)})
        return images

    async def _run_one(self, call: ToolCall) -> ToolResult:
        if call.name == "use_screen" and self.screen_mode != "never":
            try:
                task = str((_loads_lenient(call.arguments) if call.arguments else {}).get("task") or "")
            except (ValueError, AttributeError):
                task = ""
            if not task:
                return ToolResult(ok=False, output="use_screen needs a task.")
            summary, ok = await self._screen_task(task, self._say or (lambda _t: None))
            return ToolResult(ok=ok, output=summary)
        spec = self.registry.get(call.name)
        if spec is None:
            names = ", ".join(t.name for t in self.registry.all(llm_only=True))[:800]
            return ToolResult(ok=False, output=f"There is no tool named '{call.name}'. Available tools: {names}")
        args, error = parse_arguments(call.arguments, spec)
        if error is not None:
            schema = json.dumps(spec.parameters)[:600]
            return ToolResult(ok=False, output=f"Invalid arguments for {call.name}: {error}. Call it again with a JSON object matching this schema: {schema}")
        call.arguments = json.dumps(args)
        self.tool_selector.note_used(call.name)
        return await self.registry.call(call.name, args, self.ctx)

    def _result_text(self, call: ToolCall, result: ToolResult) -> str:
        out = result.output or ("OK" if result.ok else "Failed with no output.")
        if len(out) > self.max_tool_output:
            out = out[: self.max_tool_output] + f"\n[... {len(out) - self.max_tool_output} more characters truncated]"
        if result.ok and _UI_TOOL.match(call.name):
            out += _VERIFY_HINT
        return out

    async def _attach_images(self, images: list[bytes], caption: str, *, from_screen: bool = True) -> None:
        llm = self.llm
        settings = getattr(llm, "settings", None)
        provider = getattr(llm, "provider", None) or getattr(settings, "provider", "")
        model = getattr(llm, "model", "")
        if from_screen and not await self._share_ok(llm):
            note = f"{caption} [image withheld: the user has not allowed screenshots to go to this model]"
            self.history.append({"role": "user", "content": [{"type": "text", "text": note}]})
            return
        if await self._can_see(provider, model):
            parts: list[dict[str, Any]] = [{"type": "text", "text": caption}]
            parts += [{"type": "image_url", "image_url": {"url": _png_data_url(img)}} for img in images[-2:]]
            self.history.append({"role": "user", "content": parts})
            return
        description = await self._describe(images[-1]) if from_screen else ""
        note = f"{caption} (described by a vision model) {description}" if description else f"{caption} [image omitted: this model cannot see images]"
        self.history.append({"role": "user", "content": [{"type": "text", "text": note}]})

    async def _share_ok(self, llm: Any) -> bool:
        """May screen pixels go to this model? Asks once per hosted provider (``safety.privacy``)."""
        settings = getattr(llm, "settings", None)
        provider = str(getattr(llm, "provider", None) or getattr(settings, "provider", "") or "")
        model = str(getattr(llm, "model", "") or "")
        base_url = str(getattr(settings, "base_url", "") or getattr(llm, "base_url", "") or "")
        try:
            from incanta.safety import privacy

            return await privacy.ensure_consent(self.ctx, provider, model, base_url)
        except Exception as e:  # noqa: BLE001 - no answer means no pixels
            log.info("screen consent check failed: %s", e)
            return False

    async def _can_see(self, provider: str, model: str) -> bool:
        key = f"{provider}:{model}"
        if key not in self._vision:
            try:
                from incanta.brain.models import supports_vision

                self._vision[key] = await asyncio.to_thread(supports_vision, provider, model)
            except Exception:  # noqa: BLE001
                self._vision[key] = False
        return self._vision[key]

    async def _describe(self, image: bytes) -> str:
        try:
            from incanta.brain.llm import get_llm

            vision = get_llm("vision")
            if not await self._can_see(vision.provider, vision.model) and vision.model != "auto":
                return ""
            if not await self._share_ok(vision):
                return ""
            resp = await vision.chat([{
                "role": "user",
                "content": [
                    {"type": "text", "text": "Describe this screenshot for an assistant operating the computer: windows, visible text, buttons and fields with rough positions. Be concise."},
                    {"type": "image_url", "image_url": {"url": _png_data_url(image)}},
                ],
            }])
            return (resp.choices[0].message.content or "").strip()
        except Exception as e:  # noqa: BLE001
            log.info("vision description failed: %s", e)
            return ""

    # -- history ------------------------------------------------------------
    def _trimmed(self) -> list[dict[str, Any]]:
        """History that fits ``agent.history_tokens``: old turns dropped, old images and outputs shrunk."""
        msgs = [dict(m) for m in self.history]
        last_image = max((i for i, m in enumerate(msgs) if isinstance(m.get("content"), list)), default=-1)
        for i, m in enumerate(msgs):
            if isinstance(m.get("content"), list) and i != last_image:
                text = " ".join(p.get("text", "") for p in m["content"] if p.get("type") == "text")
                m["content"] = [{"type": "text", "text": text + " [older image removed]"}]
        total = sum(_msg_tokens(m) for m in msgs)
        while total > self.history_tokens:
            starts = [i for i, m in enumerate(msgs) if _is_turn_start(m)]
            if len(starts) < 2:
                break
            dropped, msgs = msgs[: starts[1]], msgs[starts[1]:]
            total -= sum(_msg_tokens(m) for m in dropped)
        if total > self.history_tokens:
            for m in msgs[:-6]:
                if m.get("role") == "tool" and isinstance(m.get("content"), str) and len(m["content"]) > 300:
                    m["content"] = m["content"][:300] + " [truncated]"
        return msgs

    def _repair_after_interrupt(self) -> None:
        """Keep history valid after a cancel: every tool call needs a result."""
        if not self.history:
            return
        answered = {m.get("tool_call_id") for m in self.history if m.get("role") == "tool"}
        for m in reversed(self.history):
            if m.get("role") == "assistant" and m.get("tool_calls"):
                for tc in m["tool_calls"]:
                    if tc["id"] not in answered:
                        self.history.append({"role": "tool", "tool_call_id": tc["id"], "content": "Interrupted by the user."})
                break
            if _is_turn_start(m):
                break
        if self.history[-1].get("role") != "assistant" or self.history[-1].get("tool_calls"):
            self.history.append({"role": "assistant", "content": "(Stopped: the user interrupted.)"})


def _safe_args_json(raw: str) -> str:
    try:
        parsed = _loads_lenient(raw) if raw else {}
        return json.dumps(parsed if isinstance(parsed, dict) else {})
    except ValueError:
        return "{}"


def _zoom_box(spec: dict[str, int] | None) -> tuple[int, int, int, int] | None:
    if not spec:
        return None
    return spec["x"], spec["y"], spec["w"], spec["h"]


async def _text_stream(llm: Any, messages: list[dict[str, Any]], stats: Any) -> AsyncIterator[str]:
    """Plain text deltas from ``llm.stream_text``, or from raw chunks of ``llm.stream``."""
    if hasattr(llm, "stream_text"):
        async for text in llm.stream_text(messages, stats=stats):
            yield text
        return
    stats.started = time.monotonic()
    async for chunk in llm.stream(messages):
        choices = getattr(chunk, "choices", None)
        delta = choices[0].delta if choices else None
        text = getattr(delta, "content", None) if delta is not None else None
        if text:
            if stats.first_token_at is None:
                stats.first_token_at = time.monotonic()
            stats.chars += len(text)
            yield text
