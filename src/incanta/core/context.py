"""Per-session context handed to every tool call.

A runtime (voice, text chat, LiveKit, MCP) builds one ``ToolContext`` and
supplies the callbacks that fit its medium:

  confirm(prompt, risk) -> bool   voice: speak + listen for yes/no; overlay: buttons; CLI: input()
  say(text)                       progress narration ("Opening settings...")

Safety policy (config ``safety.*``):
  safety.mode = "normal" | "careful" | "trusted"
      normal  : ask before MEDIUM and HIGH
      careful : ask before LOW, MEDIUM and HIGH
      trusted : ask only before HIGH
  safety.dry_run = false        describe actions instead of performing them
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from incanta.core.events import BUS, EventBus

if TYPE_CHECKING:
    from incanta.core.tools import Risk, ToolResult

log = logging.getLogger("incanta.context")

ConfirmFn = Callable[[str, int], Awaitable[bool]]
SayFn = Callable[[str], Awaitable[None]]

_MODE_THRESHOLD = {"careful": 1, "normal": 2, "trusted": 3}


async def _deny(prompt: str, risk: int) -> bool:
    log.warning("No confirm handler; denying: %s", prompt)
    return False


async def _silent(text: str) -> None:
    return None


@dataclass
class ToolContext:
    confirm_fn: ConfirmFn = _deny
    say_fn: SayFn = _silent
    bus: EventBus = field(default_factory=lambda: BUS)
    mode: str = "normal"
    dry_run: bool = False
    # Which runtime is driving: "voice" | "text" | "livekit" | "mcp" | "macro" | "test"
    origin: str = "text"
    # Free-form per-session scratch space (e.g. last set-of-marks, current macro recording).
    state: dict[str, Any] = field(default_factory=dict)
    audit_path: Any = None  # pathlib.Path | None
    # Actions approved this session, so "yes, and don't ask again" works.
    _approved: set[str] = field(default_factory=set)
    _confirm_seq: int = 0

    @classmethod
    def from_config(cls, **kw: Any) -> "ToolContext":
        from incanta.config import get_config

        cfg = get_config()
        kw.setdefault("mode", cfg.get("safety.mode", "normal"))
        kw.setdefault("dry_run", bool(cfg.get("safety.dry_run", False)))
        kw.setdefault("audit_path", cfg.state_dir / "audit.jsonl")
        return cls(**kw)

    @property
    def confirm_threshold(self) -> int:
        return _MODE_THRESHOLD.get(self.mode, 2)

    def emit(self, kind: str, **data: Any) -> None:
        self.bus.emit(kind, **data)

    async def say(self, text: str) -> None:
        self.emit("reply", text=text, final=False, progress=True)
        await self.say_fn(text)

    async def confirm(self, prompt: str, risk: int = 2) -> bool:
        self._confirm_seq += 1
        cid = f"c{self._confirm_seq}"
        self.emit("confirm", id=cid, prompt=prompt, risk=int(risk))
        approved = bool(await self.confirm_fn(prompt, int(risk)))
        self.emit("confirm_result", id=cid, approved=approved)
        return approved

    async def require(self, risk: "Risk | int", description: str, *, tool: str | None = None) -> None:
        """Ask for permission if ``risk`` meets the session threshold.

        Raises PermissionDenied when declined. Tools call this directly when
        the real risk depends on their arguments.
        """
        from incanta.core.tools import PermissionDenied

        risk = int(risk)
        if risk < self.confirm_threshold:
            return
        key = f"{tool}:{description}"
        if key in self._approved:
            return
        if not await self.confirm(description, risk):
            raise PermissionDenied(f"user declined: {description}")
        self._approved.add(key)

    def audit(self, name: str, args: dict[str, Any], result: "ToolResult", risk: Any, elapsed: float) -> None:
        if self.audit_path is None:
            return
        try:
            rec = {
                "ts": time.time(),
                "origin": self.origin,
                "tool": name,
                "args": args,
                "risk": int(risk),
                "ok": result.ok,
                "output": result.output[:300],
                "elapsed": round(elapsed, 3),
                "dry_run": self.dry_run,
            }
            with open(self.audit_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, default=str) + "\n")
        except Exception:  # noqa: BLE001
            log.debug("audit write failed", exc_info=True)
