"""Framework-agnostic tool registry.

Every capability Incanta has is a *tool*: a plain Python function (sync or async)
registered with ``@tool``. The registry turns type hints + the docstring into a
JSON schema, so the same tool is usable by:

  * the built-in agent loop (OpenAI-compatible function calling)
  * the LiveKit runtime (wrapped as raw-schema function tools)
  * the MCP server (exposed to Claude Code, Cursor, other agents)

Writing a tool::

    from incanta.core.tools import tool, Risk, ToolContext

    @tool(risk=Risk.LOW, category="audio")
    async def set_volume(ctx: ToolContext, percent: int, app: str | None = None) -> str:
        '''Set the output volume.

        Args:
            percent: 0-150.
            app: Only change this application's volume (e.g. "spotify").
        '''
        ...
        return "Volume set to 40%"

Rules:
  * First parameter may be ``ctx: ToolContext`` (it is injected, not in the schema).
  * The docstring's first paragraph is the description the LLM sees; ``Args:``
    lines describe parameters. Keep both short and concrete.
  * Return ``str`` or ``ToolResult``. Raise exceptions freely: the registry
    turns them into an error result the LLM can read.
  * ``risk`` is the *baseline* risk. If risk depends on the arguments (shell
    commands, file paths) call ``await ctx.require(Risk.HIGH, "delete ~/x")``
    inside the tool; it asks the user and raises ``PermissionDenied`` on "no".
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
import types
import typing
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Callable, Literal, get_args, get_origin

log = logging.getLogger("incanta.tools")


class Risk(IntEnum):
    SAFE = 0      # read-only: list windows, read screen, get volume
    LOW = 1       # reversible UI/system actions: type, click, volume, media, focus
    MEDIUM = 2    # persistent changes: write files, install packages, send messages, toggle wifi
    HIGH = 3      # destructive or privileged: delete, sudo, kill, shutdown, format


class PermissionDenied(Exception):
    """Raised when the user (or policy) declines an action."""


@dataclass
class ToolResult:
    ok: bool = True
    output: str = ""
    data: Any = None
    # PNG bytes to show the LLM (vision models). The agent attaches it to the next turn.
    image: bytes | None = None

    def __str__(self) -> str:
        return self.output


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    func: Callable[..., Any]
    risk: Risk = Risk.SAFE
    category: str = "general"
    wants_ctx: bool = False
    # Shown on the confirm prompt; may use {arg} placeholders.
    confirm: str | None = None
    # If False the tool is hidden from the LLM (still callable by router/macros/MCP).
    llm_visible: bool = True

    def openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


# ---------------------------------------------------------------------------
# Schema generation
# ---------------------------------------------------------------------------

_ARG_LINE = re.compile(r"^\s{2,}(\*{0,2}\w+)\s*(?:\([^)]*\))?\s*:\s*(.*)$")


def _parse_docstring(doc: str | None) -> tuple[str, dict[str, str]]:
    if not doc:
        return "", {}
    doc = inspect.cleandoc(doc)
    lines = doc.splitlines()
    desc_lines: list[str] = []
    args: dict[str, str] = {}
    section = "desc"
    current: str | None = None
    for line in lines:
        stripped = line.strip()
        if stripped.lower() in {"args:", "arguments:", "parameters:"}:
            section = "args"
            continue
        if stripped.lower() in {"returns:", "raises:", "examples:", "example:"}:
            section = "skip"
            continue
        if section == "desc":
            desc_lines.append(line)
        elif section == "args":
            m = _ARG_LINE.match("  " + line if not line.startswith("  ") else line)
            if m and not line.startswith("        "):
                current = m.group(1).lstrip("*")
                args[current] = m.group(2).strip()
            elif current and stripped:
                args[current] += " " + stripped
    description = "\n".join(desc_lines).strip()
    return description, args


def _json_type(tp: Any) -> dict[str, Any]:
    if tp is inspect.Parameter.empty or tp is Any:
        return {"type": "string"}
    origin = get_origin(tp)
    args = get_args(tp)
    if origin in (typing.Union, types.UnionType):
        non_none = [a for a in args if a is not type(None)]
        if len(non_none) == 1:
            return _json_type(non_none[0])
        return {"anyOf": [_json_type(a) for a in non_none]}
    if origin is Literal:
        vals = list(args)
        base = "integer" if all(isinstance(v, int) for v in vals) else "string"
        return {"type": base, "enum": vals}
    if origin in (list, tuple, set) or tp in (list, tuple, set):
        item = _json_type(args[0]) if args else {"type": "string"}
        return {"type": "array", "items": item}
    if origin is dict or tp is dict:
        return {"type": "object"}
    if tp is bool:
        return {"type": "boolean"}
    if tp is int:
        return {"type": "integer"}
    if tp is float:
        return {"type": "number"}
    return {"type": "string"}


def _build_schema(func: Callable[..., Any], arg_docs: dict[str, str]) -> tuple[dict[str, Any], bool]:
    sig = inspect.signature(func)
    try:
        hints = typing.get_type_hints(func)
    except Exception:
        hints = {}
    props: dict[str, Any] = {}
    required: list[str] = []
    wants_ctx = False
    for i, (pname, param) in enumerate(sig.parameters.items()):
        ann = hints.get(pname, param.annotation)
        if i == 0 and (pname in {"ctx", "context"} or getattr(ann, "__name__", "") == "ToolContext"):
            wants_ctx = True
            continue
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        schema = _json_type(ann)
        if pname in arg_docs:
            schema["description"] = arg_docs[pname]
        if param.default is inspect.Parameter.empty:
            required.append(pname)
        elif param.default is not None and isinstance(param.default, (str, int, float, bool)):
            schema["default"] = param.default
        props[pname] = schema
    params: dict[str, Any] = {"type": "object", "properties": props}
    if required:
        params["required"] = required
    return params, wants_ctx


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> ToolSpec:
        if spec.name in self._tools and self._tools[spec.name].func is not spec.func:
            log.debug("tool %s re-registered (overriding)", spec.name)
        self._tools[spec.name] = spec
        return spec

    def unregister(self, name: str) -> None:
        self._tools.pop(name, None)

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    def __len__(self) -> int:
        return len(self._tools)

    def all(self, *, categories: set[str] | None = None, llm_only: bool = False) -> list[ToolSpec]:
        out = list(self._tools.values())
        if categories is not None:
            out = [t for t in out if t.category in categories]
        if llm_only:
            out = [t for t in out if t.llm_visible]
        return sorted(out, key=lambda t: (t.category, t.name))

    def openai_schemas(self, **kw: Any) -> list[dict[str, Any]]:
        return [t.openai_schema() for t in self.all(llm_only=True, **kw)]

    async def call(self, name: str, args: dict[str, Any] | None, ctx: "ToolContext") -> ToolResult:
        spec = self._tools.get(name)
        if spec is None:
            return ToolResult(ok=False, output=f"Unknown tool '{name}'.")
        args = dict(args or {})
        started = time.monotonic()
        ctx.emit("tool_call", name=name, args=args, risk=int(spec.risk))
        try:
            from incanta.core.preflight import Blocked, before_tool

            try:
                await before_tool(ctx, spec, args, _format_confirm(spec, args))
                simulate = ctx.dry_run and spec.risk > Risk.SAFE
            except Blocked as e:
                if not e.simulate:
                    raise
                simulate = True
            if simulate:
                result = ToolResult(ok=True, output=f"[dry-run] would call {name}({args})")
            else:
                call_args = ([ctx] if spec.wants_ctx else [])
                raw = spec.func(*call_args, **args)
                if inspect.isawaitable(raw):
                    raw = await raw
                result = raw if isinstance(raw, ToolResult) else ToolResult(ok=True, output="" if raw is None else str(raw))
        except PermissionDenied as e:
            result = ToolResult(ok=False, output=f"Cancelled: {e or 'user declined'}")
        except TypeError as e:
            result = ToolResult(ok=False, output=f"Bad arguments for {name}: {e}")
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - tools must never crash the agent
            if isinstance(e, _EXPECTED_ERRORS) or type(e).__name__ == "InputError":
                log.info("tool %s: %s", name, e)
            else:
                log.exception("tool %s failed", name)
            result = ToolResult(ok=False, output=f"Error in {name}: {type(e).__name__}: {e}")
        elapsed = time.monotonic() - started
        ctx.audit(name, args, result, spec.risk, elapsed)
        ctx.emit("tool_result", name=name, ok=result.ok, output=result.output[:500], elapsed=elapsed)
        return result


# Errors that mean "not found / not possible", not a bug: no traceback for these
# (InputError too, matched by name: a missing input helper is a setup problem).
_EXPECTED_ERRORS = (LookupError, FileNotFoundError, NotADirectoryError)


def _format_confirm(spec: ToolSpec, args: dict[str, Any]) -> str:
    if spec.confirm:
        try:
            return spec.confirm.format(**args)
        except Exception:
            pass
    shown = ", ".join(f"{k}={v!r}" for k, v in args.items())
    return f"{spec.name}({shown})"


REGISTRY = ToolRegistry()


def tool(
    func: Callable[..., Any] | None = None,
    *,
    name: str | None = None,
    risk: Risk = Risk.SAFE,
    category: str = "general",
    confirm: str | None = None,
    llm_visible: bool = True,
    registry: ToolRegistry | None = None,
) -> Any:
    """Register a function as a Incanta tool. Usable as ``@tool`` or ``@tool(...)``."""

    def wrap(fn: Callable[..., Any]) -> Callable[..., Any]:
        description, arg_docs = _parse_docstring(fn.__doc__)
        params, wants_ctx = _build_schema(fn, arg_docs)
        spec = ToolSpec(
            name=name or fn.__name__,
            description=description or fn.__name__.replace("_", " "),
            parameters=params,
            func=fn,
            risk=risk,
            category=category,
            wants_ctx=wants_ctx,
            confirm=confirm,
            llm_visible=llm_visible,
        )
        (registry if registry is not None else REGISTRY).register(spec)
        fn.__incanta_tool__ = spec  # type: ignore[attr-defined]
        return fn

    return wrap(func) if func is not None else wrap


# Imported late to avoid a cycle; re-exported for convenience.
from incanta.core.context import ToolContext  # noqa: E402

__all__ = [
    "Risk",
    "PermissionDenied",
    "ToolResult",
    "ToolSpec",
    "ToolRegistry",
    "REGISTRY",
    "tool",
    "ToolContext",
]
