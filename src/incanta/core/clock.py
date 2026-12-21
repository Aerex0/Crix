"""Per-turn latency telemetry: where the time goes between "you stop talking"
and "something happens".

A :class:`Clock` listens on the EventBus and folds the events of one request
into a :class:`Timeline` of marks (monotonic seconds). Each finished turn is
appended as one JSON line to ``<state_dir>/runs/<run-id>.jsonl`` so it can be
replayed later (``incanta replay last``) and summarised as p50/p95 tables.

Marks, in the order they usually happen:

  speech_end        the VAD decided the user stopped talking
  transcript_final  the final transcript is known (``transcript`` final=True works too)
  llm_first_token   the first streamed token of the first model call
  line_dispatched   a streamed line command was parsed and handed to the executor
  tool_call         the first tool call started (router or model)
  input_posted      an OS input event / app API request was sent
  screen_reacted    the first screen change after that input was seen
  first_reply       the first text the user is told (not progress narration)
  first_audio       the first synthesized audio started playing (``tts_started``)
  done              the agent went idle

The six clocks derived from them (milliseconds):

  stt       speech_end → transcript_final
  think     transcript_final → llm_first_token (time to first token)
  dispatch  llm_first_token (or transcript_final on the fast path) → first action
  input     first action → input_posted
  react     input_posted → screen_reacted
  reply     origin → first audio (or first reply text when there is no TTS)

``origin`` is the earliest of speech_end / transcript_final / turn start, so a
typed request still gets a timeline. Every emitter may pass ``t=time.monotonic()``
and ``turn_id``; without ``t`` the clock stamps the event when it arrives, which
is the same instant because the bus calls handlers synchronously.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sys
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from incanta.core.events import Event, EventBus

log = logging.getLogger("incanta.clock")

MARKS = (
    "speech_end", "transcript_final", "llm_first_token", "line_dispatched", "tool_call",
    "input_posted", "screen_reacted", "first_reply", "first_audio", "done",
)
CLOCKS = ("stt", "think", "dispatch", "input", "react", "reply", "total")

# Events the clock reacts to. Kinds in the first group map 1:1 to a mark.
_LINE_CHARS = 80   # a dispatched line is logged this long at most: typed text can be private
_DIRECT = {"speech_end", "transcript_final", "llm_first_token", "line_dispatched", "input_posted", "screen_reacted"}
KINDS = _DIRECT | {"transcript", "tool_call", "reply", "tts_started", "state"}

# A transcript that arrives this long after speech_end belongs to a new turn.
_STALE_S = 30.0
_KEEP_RUNS = 50


def _ms(a: float | None, b: float | None) -> float | None:
    if a is None or b is None:
        return None
    return round((b - a) * 1000.0, 1)


@dataclass
class Timeline:
    """Marks for one user request, in monotonic seconds."""

    turn_id: str
    started: float
    text: str = ""
    marks: dict[str, float] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    tools: list[str] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    explicit_id: bool = False

    def mark(self, name: str, t: float) -> None:
        """Record ``name`` at ``t``; only the first occurrence is kept as the mark."""
        self.counts[name] = self.counts.get(name, 0) + 1
        self.marks.setdefault(name, t)

    @property
    def origin(self) -> float:
        for name in ("speech_end", "transcript_final"):
            if name in self.marks:
                return min(self.marks[name], self.started)
        return self.started

    @property
    def active(self) -> bool:
        """True once anything beyond "the user spoke" happened."""
        return any(k not in ("speech_end",) for k in self.marks)

    def first_action(self) -> float | None:
        ts = [self.marks[k] for k in ("line_dispatched", "tool_call") if k in self.marks]
        return min(ts) if ts else None

    def clocks(self) -> dict[str, float | None]:
        m = self.marks.get
        action = self.first_action()
        before_action = m("llm_first_token") or m("transcript_final") or self.origin
        reply_at = m("first_audio") or m("first_reply")
        return {
            "stt": _ms(m("speech_end"), m("transcript_final")),
            "think": _ms(m("transcript_final") or self.origin, m("llm_first_token")),
            "dispatch": _ms(before_action, action),
            "input": _ms(action, m("input_posted")),
            "react": _ms(m("input_posted"), m("screen_reacted")),
            "reply": _ms(self.origin, reply_at),
            "total": _ms(self.origin, m("done")),
        }

    def relative(self) -> dict[str, float]:
        """Every mark as milliseconds since the origin."""
        o = self.origin
        return {k: round((v - o) * 1000.0, 1) for k, v in sorted(self.marks.items(), key=lambda kv: kv[1])}

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "wall": round(time.time() - (time.monotonic() - self.origin), 3),
            "text": self.text[:200],
            "marks": self.relative(),
            "clocks": self.clocks(),
            "counts": dict(self.counts),
            "tools": self.tools[:20],
            "lines": self.lines[:40],
            "fast_path": "tool_call" in self.marks and "llm_first_token" not in self.marks,
        }


# ---------------------------------------------------------------------------
# Writer
# ---------------------------------------------------------------------------


def runs_dir() -> Path:
    from incanta.config import get_config

    d = get_config().state_dir / "runs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def new_run_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid() % 100000:05d}"


class RunWriter:
    """Appends finished turns as JSON lines to one file per session."""

    def __init__(self, directory: Path | None = None, run_id: str | None = None, *, origin: str = "") -> None:
        self.directory = directory or runs_dir()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.run_id = run_id or new_run_id()
        self.path = self.directory / f"{self.run_id}.jsonl"
        self._origin = origin
        self._started = False

    def write(self, turn: dict[str, Any]) -> None:
        try:
            with open(self.path, "a", encoding="utf-8") as fh:
                if not self._started:
                    meta = {"type": "run", "run_id": self.run_id, "started": time.time(), "origin": self._origin}
                    fh.write(json.dumps(meta) + "\n")
                    self._started = True
                    _prune(self.directory)
                fh.write(json.dumps({"type": "turn", **turn}, default=str) + "\n")
        except OSError:
            log.debug("could not write timing run", exc_info=True)


def _prune(directory: Path, keep: int = _KEEP_RUNS) -> None:
    files = sorted(directory.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    for p in files[:-keep]:
        try:
            p.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Clock
# ---------------------------------------------------------------------------


class Clock:
    """Turns EventBus traffic into per-turn timelines."""

    def __init__(self, bus: EventBus, *, writer: RunWriter | None = None, keep: int = 200,
                 now: Callable[[], float] = time.monotonic,
                 on_turn: Callable[[dict[str, Any]], None] | None = None) -> None:
        self.bus = bus
        self.writer = writer
        self.now = now
        self.on_turn = on_turn
        self.current: Timeline | None = None
        self.turns: deque[dict[str, Any]] = deque(maxlen=keep)
        self._unsub: Callable[[], None] | None = None

    def attach(self) -> "Clock":
        if self._unsub is None:
            self._unsub = self.bus.subscribe(self.on_event, set(KINDS))
        return self

    def detach(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        self.close()

    # -- turn lifecycle -----------------------------------------------------
    def _start(self, t: float, turn_id: str | None = None) -> Timeline:
        self.close()
        self.current = Timeline(turn_id=turn_id or uuid.uuid4().hex[:8], started=t, explicit_id=bool(turn_id))
        return self.current

    def _ensure(self, t: float, turn_id: str | None) -> Timeline:
        cur = self.current
        if cur is None:
            return self._start(t, turn_id)
        if turn_id and cur.explicit_id and cur.turn_id != turn_id:
            return self._start(t, turn_id)
        if turn_id and not cur.explicit_id:
            cur.turn_id, cur.explicit_id = turn_id, True
        return cur

    def close(self) -> dict[str, Any] | None:
        """Finish the open turn (if it did anything) and record it."""
        cur, self.current = self.current, None
        if cur is None or not cur.active:
            return None
        rec = cur.to_dict()
        self.turns.append(rec)
        if self.writer is not None:
            self.writer.write(rec)
        if self.on_turn is not None:
            try:
                self.on_turn(rec)
            except Exception:  # noqa: BLE001
                log.debug("on_turn callback failed", exc_info=True)
        return rec

    # -- event handling -----------------------------------------------------
    def on_event(self, ev: Event) -> None:
        d = ev.data
        raw_t = d.get("t")
        t = float(raw_t) if isinstance(raw_t, (int, float)) else self.now()
        turn_id = d.get("turn_id")
        turn_id = str(turn_id) if turn_id else None
        kind = ev.kind

        if kind == "speech_end":
            self._start(t, turn_id).mark("speech_end", t)
            return
        if kind in ("transcript", "transcript_final"):
            if kind == "transcript" and (not d.get("final") or d.get("mode") == "dictation"):
                return
            cur = self.current
            fresh = (
                cur is not None
                and "transcript_final" not in cur.marks
                and t - cur.started < _STALE_S
                and not (turn_id and cur.explicit_id and cur.turn_id != turn_id)
            )
            cur = self._ensure(t, turn_id) if fresh else self._start(t, turn_id)
            cur.mark("transcript_final", t)
            cur.text = str(d.get("text") or cur.text)
            return
        if kind == "state":
            state = d.get("state")
            if state == "thinking" and self.current is None:
                self._start(t, turn_id)
            elif state == "idle" and self.current is not None and self.current.active:
                self.current.mark("done", t)
                self.close()
            return
        if kind in _DIRECT:
            cur = self._ensure(t, turn_id)
            cur.mark(kind, t)
            if kind == "line_dispatched" and d.get("line"):
                cur.lines.append(str(d["line"])[:_LINE_CHARS])
            return
        if kind == "tool_call":
            cur = self._ensure(t, turn_id)
            cur.mark("tool_call", t)
            if d.get("name"):
                cur.tools.append(str(d["name"]))
            return
        if kind == "reply":
            if d.get("final") or d.get("progress") or not str(d.get("text") or "").strip():
                return
            self._ensure(t, turn_id).mark("first_reply", t)
            return
        if kind == "tts_started":
            self._ensure(t, turn_id).mark("first_audio", t)

    # -- queries -----------------------------------------------------------
    def recent(self, n: int = 20) -> list[dict[str, Any]]:
        return list(self.turns)[-n:]


_CLOCK: Clock | None = None


def install(bus: EventBus | None = None, *, record: bool = True, origin: str = "") -> Clock | None:
    """Start the process-wide clock (idempotent). Returns None when disabled in config."""
    global _CLOCK
    if _CLOCK is not None:
        return _CLOCK
    from incanta.config import get_config
    from incanta.core.events import BUS

    if not bool(get_config().get("telemetry.enabled", True)):
        return None
    writer = None
    if record and bool(get_config().get("telemetry.record_runs", True)):
        try:
            writer = RunWriter(origin=origin)
        except OSError:
            log.debug("runs dir unavailable", exc_info=True)
    _CLOCK = Clock(bus or BUS, writer=writer).attach()
    return _CLOCK


def get_clock() -> Clock | None:
    return _CLOCK


def uninstall() -> None:
    global _CLOCK
    if _CLOCK is not None:
        _CLOCK.detach()
    _CLOCK = None


# ---------------------------------------------------------------------------
# Loading and statistics
# ---------------------------------------------------------------------------


def list_runs(directory: Path | None = None) -> list[Path]:
    d = directory or runs_dir()
    return sorted(d.glob("*.jsonl"), key=lambda p: (p.stat().st_mtime, p.name))


def resolve_run(ref: str = "last", directory: Path | None = None) -> Path | None:
    runs = list_runs(directory)
    if not runs:
        return None
    if ref in ("", "last", "latest"):
        return runs[-1]
    p = Path(ref)
    if p.is_file():
        return p
    hits = [r for r in runs if r.stem == ref] or [r for r in runs if r.stem.startswith(ref)]
    return hits[-1] if hits else None


def load_run(path: Path) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict) and rec.get("type", "turn") == "turn":
            turns.append(rec)
    return turns


def percentile(values: Iterable[float], p: float) -> float | None:
    """Linear-interpolated percentile (p in 0..100); None for no values."""
    xs = sorted(float(v) for v in values)
    if not xs:
        return None
    k = (len(xs) - 1) * p / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    return round(xs[lo] + (xs[hi] - xs[lo]) * (k - lo), 1)


def summarize(turns: list[dict[str, Any]], keys: Iterable[str] = CLOCKS, source: str = "clocks") -> dict[str, dict[str, float | int | None]]:
    """``{clock: {"n", "p50", "p95"}}`` over the turns that have that clock."""
    out: dict[str, dict[str, float | int | None]] = {}
    for k in keys:
        vals = [t[source][k] for t in turns if isinstance(t.get(source), dict) and t[source].get(k) is not None]
        out[k] = {"n": len(vals), "p50": percentile(vals, 50), "p95": percentile(vals, 95)}
    return out


def _fmt(v: float | None) -> str:
    return "-" if v is None else f"{v:.0f}"


def timeline_rows(turns: list[dict[str, Any]]) -> tuple[list[str], list[list[str]]]:
    header = ["#", "request", *CLOCKS, "tools"]
    rows = []
    for i, t in enumerate(turns, 1):
        c = t.get("clocks", {})
        tools = ",".join(t.get("tools", [])[:3]) or ("-" if not t.get("fast_path") else "")
        rows.append([str(i), (t.get("text") or "")[:32], *[_fmt(c.get(k)) for k in CLOCKS], tools])
    return header, rows


def summary_rows(turns: list[dict[str, Any]]) -> tuple[list[str], list[list[str]]]:
    s = summarize(turns)
    header = ["clock", "n", "p50 ms", "p95 ms"]
    return header, [[k, str(v["n"]), _fmt(v["p50"]), _fmt(v["p95"])] for k, v in s.items()]  # type: ignore[arg-type]


def render_text(header: list[str], rows: list[list[str]]) -> str:
    """Plain aligned table; numbers right-aligned."""
    widths = [max(len(header[i]), *(len(r[i]) for r in rows)) if rows else len(header[i]) for i in range(len(header))]

    def line(cells: list[str]) -> str:
        out = []
        for i, c in enumerate(cells):
            numeric = c.replace(".", "").replace("-", "").isdigit() or c == "-"
            out.append(c.rjust(widths[i]) if numeric and i else c.ljust(widths[i]))
        return "  ".join(out).rstrip()

    return "\n".join([line(header), line(["-" * w for w in widths]), *(line(r) for r in rows)])


# ---------------------------------------------------------------------------
# CLI: incanta replay [run-id|last]
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="incanta replay", description="Show per-turn latency timelines of a recorded session.")
    p.add_argument("run", nargs="?", default="last", help="run id (or prefix), a path, or 'last'")
    p.add_argument("--list", action="store_true", help="list recorded runs")
    p.add_argument("--marks", action="store_true", help="also print every mark of every turn")
    p.add_argument("--json", action="store_true", help="print the turns as JSON")
    args = p.parse_args(argv or [])

    if args.list:
        runs = list_runs()
        if not runs:
            print("No recorded runs yet. They appear after `incanta run` or `incanta chat`.")
            return 0
        for r in runs[-20:]:
            print(f"{r.stem}  {len(load_run(r))} turns")
        return 0

    path = resolve_run(args.run)
    if path is None:
        print(f"No run matching '{args.run}'. Try `incanta replay --list`.", file=sys.stderr)
        return 1
    turns = load_run(path)
    if args.json:
        print(json.dumps(turns, indent=2))
        return 0
    print(f"run {path.stem}: {len(turns)} turns (ms from the end of speech)\n")
    if not turns:
        return 0
    print(render_text(*timeline_rows(turns)))
    if args.marks:
        for i, t in enumerate(turns, 1):
            marks = "  ".join(f"{k}={v:.0f}" for k, v in t.get("marks", {}).items())
            print(f"\n#{i} {marks}")
    print()
    print(render_text(*summary_rows(turns)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
