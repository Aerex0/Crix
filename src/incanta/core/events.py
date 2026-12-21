"""Tiny in-process event bus.

Everything user-visible flows through here so the overlay, web UI, phone remote
and logs can follow along without the agent knowing about them.

Event kinds (``kind`` string, payload is a dict):
  state          {"state": "idle"|"listening"|"thinking"|"acting"|"speaking"|"error"}
  wake           {"name": str, "confidence": float}
  transcript     {"text": str, "final": bool}          what the user said
  reply          {"text": str, "final": bool}          what Incanta says (streamed chunks)
  tool_call      {"name", "args", "risk"}
  tool_result    {"name", "ok", "output", "elapsed"}
  confirm        {"id", "prompt", "risk"}              waiting for a yes/no
  confirm_result {"id", "approved": bool, "how"?}       how: now | cancel | voice | timeout (countdowns)
  confirm_countdown {"id", "prompt", "seconds", "risk", "on_timeout"}  "Pressing Send in 3… [Cancel] [Now]";
                 answer with BROKER.answer(bool, id=...) (overlay: /api/confirm) or BROKER.answer_text(speech)
  safety         {"decision", "reason", "rule"}         the gate refused a step
  privacy        {"private_app"} | {"consent", "granted", "label"}
  plan           {"steps": [str]}                      optional plan narration
  notify         {"title", "body", "urgency"}          proactive notices (watchers)
  job_finished   {"id", "command", "code", "output"}   a background shell job ended
  level          {"level": 0..1}                       mic loudness, for UI animation
  error          {"message"}
  speech_end       {"t", "turn_id", "early"?, "fast_path"?, "hangover_skipped_ms"?}  utterance closed (monotonic t)
  transcript_final {"t", "turn_id", "text", "stt_ms", "source": "full"|"early"|"fast_path"}
  barge_in         {"t", "turn_id"}                   the user spoke over Incanta; the turn was cancelled
  ui_candidates    {"tool", "args": [dict], "chosen"} ranked alternatives for a UI step ("no, the other one")
  appmap_step     {"app", "id", "index", "action", "ok", "t"}     one replayed app map step
  appmap_replay   {"app", "intent", "id", "ok", "steps", "failed_at", "reason", "elapsed_ms", "confidence"}
  appmap_recorded {"app", "intent", "id", "change": "new"|"updated"|"alias"|"healed", "steps"}
  llm_first_token {"t", "turn_id", "step", "ttft_ms", "model"}   screen mode: first streamed text
  line_dispatched {"t", "turn_id", "index", "verb", "line"}     a command line left the queue
  screen_reacted {"t", "input_t", "latency_ms", "box", "seq", "source": "capture", "turn_id"?}
                 first screen change the frame ring saw after an ``input_posted`` event

Acting modes, kill switch and the companion cursor (``core.modes``, ``core.killswitch``,
``input.guard``, drawn by ``ui/overlay_app.py``; coordinates are global logical px):
  act_mode          {"mode", "previous", "escalated"?}  background|drive|guide|dry_run
  kill_switch       {"reason", "t"}                    Esc twice / stop key: everything stopped
  takeover          {"reason", "t"}                    the user touched mouse/keyboard while driving
  companion         {"state", "label"?, "level"?}      idle|listening|thinking|working|paused|error|done
  companion_move    {"x", "y", "label"?, "action"?, "t"}  companion flies here before an action
  ink               {"op", "x", "y", "w"?, "h"?, "x2"?, "y2"?, "r"?, "label"?, "ttl"?}
                    op = point|circle|arrow|highlight|clear (guide mode drawing)
  input_posted      {"op", "t", "backend", "turn_id"?, ...}  emitted once per delivered input by the input guard

Latency marks (read by ``incanta.core.clock``; payload may carry ``t=time.monotonic()``
and ``turn_id``; without ``t`` the arrival time is used). Besides llm_first_token,
line_dispatched, input_posted, screen_reacted, speech_end and transcript_final above
(``transcript`` final=True also counts as transcript_final):
  tts_started      {"t", "turn_id"}                    first audio of the reply started playing (voice runtime)
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

log = logging.getLogger("incanta.events")


@dataclass
class Event:
    kind: str
    data: dict[str, Any] = field(default_factory=dict)
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "ts": self.ts, **self.data}


Handler = Callable[[Event], Awaitable[None] | None]


class EventBus:
    def __init__(self) -> None:
        self._handlers: list[tuple[set[str] | None, Handler]] = []
        self._queues: list[asyncio.Queue[Event]] = []

    def subscribe(self, handler: Handler, kinds: set[str] | None = None) -> Callable[[], None]:
        entry = (kinds, handler)
        self._handlers.append(entry)
        return lambda: self._handlers.remove(entry) if entry in self._handlers else None

    def queue(self, maxsize: int = 1000) -> asyncio.Queue[Event]:
        """Get a queue that receives every event (for websocket fan-out)."""
        q: asyncio.Queue[Event] = asyncio.Queue(maxsize=maxsize)
        self._queues.append(q)
        return q

    def drop_queue(self, q: asyncio.Queue[Event]) -> None:
        if q in self._queues:
            self._queues.remove(q)

    def emit(self, kind: str, **data: Any) -> None:
        ev = Event(kind, data)
        for kinds, handler in list(self._handlers):
            if kinds is not None and kind not in kinds:
                continue
            try:
                res = handler(ev)
                if asyncio.iscoroutine(res):
                    try:
                        asyncio.get_running_loop().create_task(res)
                    except RuntimeError:
                        res.close()
            except Exception:  # noqa: BLE001
                log.exception("event handler failed for %s", kind)
        for q in list(self._queues):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                pass


BUS = EventBus()
