"""Offline speed benchmark: end of speech to action, first audio and done.

    incanta bench speed                          print p50/p95 per scenario
    incanta bench speed --ttft-ms 0 --tps 0      Incanta's own overhead only
    incanta bench speed --label baseline         also save benchmarks/speed-baseline.json
    incanta bench speed --render                 rebuild BENCHMARKS.md from benchmarks/

Every run goes through the real agent loop, router, tool registry, safety
checks and latency clock. Only the slow outside world is replaced: speech to
text waits ``--stt-ms``, the model waits ``--ttft-ms`` and then streams at
``--tps`` tokens per second, the speech engine takes ``--tts-ms`` to start
talking, and a simulated app acknowledges input after ``--ack-ms`` and
changes its screen ``--react-ms`` later. No network, no model, no real input,
so anyone can rerun it and get the same shape of numbers.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import random
import shlex
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable

from incanta.core.clock import Clock, percentile
from incanta.core.context import ToolContext
from incanta.core.events import EventBus
from incanta.core.tools import Risk, ToolRegistry, ToolResult, tool

REPO = Path(__file__).resolve().parents[3]
BENCH_DIR = REPO / "benchmarks"
REPORT = REPO / "BENCHMARKS.md"
IMAGE_TOKENS = 1100  # one 1280 px screenshot, roughly, on current vision models


@dataclass
class Params:
    runs: int = 20
    seed: int = 1
    stt_ms: float = 300.0
    ttft_ms: float = 1200.0
    tps: float = 80.0
    vision_ms: float = 900.0
    tts_ms: float = 150.0
    ack_ms: float = 20.0
    react_ms: float = 150.0
    capture_ms: float = 220.0
    system_ms: float = 40.0
    jitter: float = 0.15


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------

Step = tuple[str, dict[str, Any]] | str  # a tool call, or the final spoken text


@dataclass
class Scenario:
    name: str
    utterance: str
    channel: str
    steps: list[Step] = field(default_factory=list)  # what the model does, one entry per call
    expect: tuple[str, ...] = ()
    about: str = ""


SCENARIOS: list[Scenario] = [
    Scenario("instant", "volume to fifty", "fast path", [], ("set_volume",),
             "an instant command: the router answers, no model call"),
    Scenario("compound", "turn on bluetooth and play music", "fast path", [], ("bluetooth", "media_control"),
             "two intents in one sentence, still no model call"),
    Scenario("system", "connect my sony buds", "system API",
             [("bluetooth_connect", {"name": "sony buds"}), "Connected to your Sony buds."], ("bluetooth_connect",),
             "a system tool chosen by the model"),
    Scenario("click", "click compose", "accessibility",
             [("click_element", {"name": "Compose"}), "Done."], ("click_element",),
             "press a button by its name in the element table"),
    Scenario("type", "search for flights to goa", "accessibility",
             [("type_into", {"name": "Search", "text": "flights to goa", "submit": True}), "Searching."], ("type_into",),
             "type into a field by its name and submit"),
    Scenario("answer", "what is the capital of france", "answer",
             ["The capital of France is Paris."], (),
             "a spoken answer, no tool"),
    Scenario("pixels", "click compose", "pixels",
             [("take_screenshot", {}), ("click_at", {"x": 412, "y": 188}), "Done."], ("take_screenshot", "click_at"),
             "the same click done the screen-agent way: screenshot, vision, coordinates"),
]


# ---------------------------------------------------------------------------
# Stand-ins
# ---------------------------------------------------------------------------


class Jitter:
    def __init__(self, seed: int, amount: float) -> None:
        self.rng = random.Random(seed)
        self.amount = amount

    def ms(self, base: float) -> float:
        if base <= 0:
            return 0.0
        return base * (1 + self.rng.uniform(-self.amount, self.amount))

    async def sleep(self, base_ms: float) -> None:
        d = self.ms(base_ms)
        if d > 0:
            await asyncio.sleep(d / 1000.0)


def _chunk(content: str | None = None, tool_calls: list[Any] | None = None) -> Any:
    delta = SimpleNamespace(content=content, tool_calls=tool_calls, model_extra={})
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)])


def _tokens(text: str) -> int:
    return max(1, len(text) // 4)


class ScriptedLLM:
    """Streams a scenario's steps with a model's timing; counts calls and input tokens."""

    def __init__(self, steps: list[Step], p: Params, jit: Jitter, bus: EventBus) -> None:
        self.steps = list(steps)
        self.p = p
        self.jit = jit
        self.bus = bus
        self.calls = 0
        self.tokens_in = 0
        self.images = 0
        self.provider = "bench"
        self.model = "scripted"
        self.settings = SimpleNamespace(provider="bench", model="scripted")

    async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None, **kw: Any) -> AsyncIterator[Any]:
        self.calls += 1
        self.tokens_in += _tokens(json.dumps(messages, default=str)) + _tokens(json.dumps(tools or []))
        seen_shot = any(m.get("role") == "tool" and "Screenshot" in str(m.get("content")) for m in messages)
        if seen_shot:
            self.images += 1
            self.tokens_in += IMAGE_TOKENS
        await self.jit.sleep(self.p.ttft_ms + (self.p.vision_ms if seen_shot else 0.0))
        self.bus.emit("llm_first_token", t=time.monotonic())
        step = self.steps.pop(0) if self.steps else "Done."
        per_token = 1.0 / self.p.tps if self.p.tps > 0 else 0.0
        if isinstance(step, str):
            for i in range(0, len(step), 8):
                piece = step[i:i + 8]
                if per_token:
                    await asyncio.sleep(_tokens(piece) * per_token)
                yield _chunk(content=piece)
            return
        name, args = step
        raw = json.dumps(args)
        if per_token:
            await asyncio.sleep((_tokens(name) + _tokens(raw)) * per_token)
        tc = SimpleNamespace(index=0, id=f"call_{self.calls}", function=SimpleNamespace(name=name, arguments=raw), model_extra={})
        yield _chunk(tool_calls=[tc])

    async def chat(self, *a: Any, **kw: Any) -> Any:  # pragma: no cover - the agent streams
        raise RuntimeError("the benchmark model only streams")


def build_app(p: Params, jit: Jitter) -> ToolRegistry:
    """A simulated desktop: system tools answer after a D-Bus round trip, UI tools ack then react."""
    reg = ToolRegistry()

    async def system_call(ctx: ToolContext, what: str) -> str:
        await jit.sleep(p.system_ms)
        ctx.emit("input_posted", t=time.monotonic(), how="dbus")
        return what

    async def ui_input(ctx: ToolContext, how: str) -> None:
        await jit.sleep(p.ack_ms)
        ctx.emit("input_posted", t=time.monotonic(), how=how)
        await jit.sleep(p.react_ms)  # the settle wait: the tool returns once the screen changed
        ctx.emit("screen_reacted", t=time.monotonic(), how="frame")

    @tool(registry=reg, category="audio", risk=Risk.LOW)
    async def set_volume(ctx: ToolContext, percent: int) -> str:
        """Set the output volume."""
        return await system_call(ctx, f"Volume {percent}%.")

    @tool(registry=reg, category="bluetooth", risk=Risk.LOW)
    async def bluetooth(ctx: ToolContext, on: bool) -> str:
        """Turn Bluetooth on or off."""
        return await system_call(ctx, f"Bluetooth {'on' if on else 'off'}.")

    @tool(registry=reg, category="bluetooth", risk=Risk.LOW)
    async def bluetooth_connect(ctx: ToolContext, name: str) -> str:
        """Connect a paired Bluetooth device."""
        return await system_call(ctx, f"Connected to {name}.")

    @tool(registry=reg, category="media", risk=Risk.LOW)
    async def media_control(ctx: ToolContext, action: str) -> str:
        """Play, pause, next, previous."""
        return await system_call(ctx, "Playing." if action == "play" else f"{action.title()}.")

    @tool(registry=reg, category="screen", risk=Risk.LOW)
    async def click_element(ctx: ToolContext, name: str) -> str:
        """Press a control by its accessible name."""
        await ui_input(ctx, "atspi")
        return f"Pressed {name}."

    @tool(registry=reg, category="screen", risk=Risk.LOW)
    async def type_into(ctx: ToolContext, name: str, text: str, submit: bool = False) -> str:
        """Type into a field by its accessible name."""
        await ui_input(ctx, "atspi")
        return f"Typed into {name}."

    @tool(registry=reg, category="screen")
    async def take_screenshot(ctx: ToolContext) -> ToolResult:
        """Capture the screen for the vision model."""
        await jit.sleep(p.capture_ms)
        return ToolResult(ok=True, output="Screenshot 1280x800 attached.")

    @tool(registry=reg, category="input", risk=Risk.LOW)
    async def click_at(ctx: ToolContext, x: int, y: int) -> str:
        """Click at screen coordinates."""
        await ui_input(ctx, "pointer")
        return f"Clicked at {x},{y}."

    return reg


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------


def _quiet_prompt() -> Callable[[], None]:
    """Freeze the desktop facts so no compositor is queried; returns an undo function."""
    import incanta.brain.prompt as prompt
    from incanta.config import get_config

    cfg = get_config()
    old_mem = cfg.get("memory.enabled", True)
    cfg.set("memory.enabled", False)
    old_cache = prompt._CACHE.get("desktop")
    prompt._CACHE["desktop"] = (time.monotonic() + 1e9, "Desktop: simulated\nActive window: Mail")

    def undo() -> None:
        cfg.set("memory.enabled", old_mem)
        if old_cache is None:
            prompt._CACHE.pop("desktop", None)
        else:
            prompt._CACHE["desktop"] = old_cache

    return undo


async def run_once(sc: Scenario, p: Params, jit: Jitter) -> dict[str, Any]:
    from incanta.brain.agent import IncantaAgent

    bus = EventBus()
    clock = Clock(bus).attach()
    reg = build_app(p, jit)
    llm = ScriptedLLM(sc.steps, p, jit, bus)
    ctx = ToolContext(bus=bus, mode="normal", origin="bench", audit_path=None, confirm_fn=_approve)
    agent = IncantaAgent(ctx, reg, llm, use_router=True)
    agent.stream_replies = True
    agent.screen_mode = "never"  # these scenarios script JSON tool calls

    bus.emit("speech_end", t=time.monotonic())
    await jit.sleep(p.stt_ms)
    bus.emit("transcript", text=sc.utterance, final=True, t=time.monotonic())
    said: list[str] = []
    first = True
    async for sentence in agent.run_turn(sc.utterance):
        said.append(sentence)
        if first:
            first = False
            await jit.sleep(p.tts_ms)  # the speech engine renders the first sentence
            bus.emit("tts_started", t=time.monotonic())
    clock.detach()
    turn = clock.turns[-1] if clock.turns else {"marks": {}, "clocks": {}, "tools": []}
    ok = all(t in turn.get("tools", []) for t in sc.expect) and bool(" ".join(said).strip())
    return {
        "scenario": sc.name,
        "marks": turn.get("marks", {}),
        "clocks": turn.get("clocks", {}),
        "tools": turn.get("tools", []),
        "model_calls": llm.calls,
        "tokens_in": llm.tokens_in,
        "images": llm.images,
        "reply": " ".join(said)[:120],
        "success": ok,
    }


async def _approve(prompt: str, risk: int) -> bool:
    return True


async def run_all(p: Params, names: list[str] | None = None) -> list[dict[str, Any]]:
    undo = _quiet_prompt()
    try:
        out: list[dict[str, Any]] = []
        for i, sc in enumerate(s for s in SCENARIOS if not names or s.name in names):
            jit = Jitter(p.seed * 1000 + i, p.jitter)
            for _ in range(p.runs):
                out.append(await run_once(sc, p, jit))
        return out
    finally:
        undo()


# ---------------------------------------------------------------------------
# Summaries and the report
# ---------------------------------------------------------------------------

COLUMNS = (
    ("action", "input_posted"),
    ("first audio", "first_audio"),
    ("done", "done"),
)


def summarize_runs(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    order = [s.name for s in SCENARIOS]
    by: dict[str, list[dict[str, Any]]] = {}
    for r in runs:
        by.setdefault(r["scenario"], []).append(r)
    for name in sorted(by, key=lambda n: order.index(n) if n in order else 99):
        rs = by[name]
        sc = next((s for s in SCENARIOS if s.name == name), None)
        row: dict[str, Any] = {"scenario": name, "channel": sc.channel if sc else "", "n": len(rs)}
        for label, mark in COLUMNS:
            vals = [r["marks"][mark] for r in rs if mark in r.get("marks", {})]
            row[label] = (percentile(vals, 50), percentile(vals, 95))
        row["model calls"] = round(sum(r["model_calls"] for r in rs) / len(rs), 1)
        row["tokens in"] = round(sum(r["tokens_in"] for r in rs) / len(rs))
        row["images"] = round(sum(r["images"] for r in rs) / len(rs), 1)
        row["success"] = f"{sum(r['success'] for r in rs)}/{len(rs)}"
        rows.append(row)
    return rows


def _pair(v: tuple[float | None, float | None]) -> str:
    a, b = v
    return "-" if a is None else f"{a:.0f} / {b:.0f}"


def markdown_table(rows: list[dict[str, Any]]) -> str:
    head = "| scenario | channel | action p50 / p95 | first audio p50 / p95 | done p50 / p95 | model calls | tokens in | screenshots | success |"
    sep = "|---|---|---:|---:|---:|---:|---:|---:|---:|"
    lines = [head, sep]
    for r in rows:
        lines.append(f"| {r['scenario']} | {r['channel']} | {_pair(r['action'])} | {_pair(r['first audio'])} | "
                     f"{_pair(r['done'])} | {r['model calls']} | {r['tokens in']} | {r['images']} | {r['success']} |")
    return "\n".join(lines)


def text_table(rows: list[dict[str, Any]]) -> str:
    from incanta.core.clock import render_text

    header = ["scenario", "channel", "action", "first audio", "done", "calls", "tokens", "success"]
    body = [[r["scenario"], r["channel"], _pair(r["action"]), _pair(r["first audio"]), _pair(r["done"]),
             str(r["model calls"]), str(r["tokens in"]), r["success"]] for r in rows]
    return render_text(header, body)


def machine() -> str:
    cpu = platform.processor() or platform.machine()
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    return f"{cpu}, {platform.system()} {platform.release()}, Python {platform.python_version()}"


def git_rev() -> str:
    try:
        return subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True,
                              text=True, timeout=3).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def params_line(p: dict[str, Any]) -> str:
    return (f"{p['runs']} runs per scenario, seed {p['seed']}; speech to text {p['stt_ms']:.0f} ms, "
            f"model {p['ttft_ms']:.0f} ms to first token at {p['tps']:.0f} tokens/s"
            f"{' (instant)' if not p['tps'] else ''}, +{p['vision_ms']:.0f} ms when a screenshot is attached, "
            f"speech engine {p['tts_ms']:.0f} ms to first audio, jitter ±{p['jitter'] * 100:.0f}%; "
            f"the simulated app acknowledges input in {p['ack_ms']:.0f} ms and changes its screen {p['react_ms']:.0f} ms later, "
            f"a system call takes {p['system_ms']:.0f} ms and a screenshot {p['capture_ms']:.0f} ms")


def save_raw(label: str, title: str, note: str, command: str, p: Params, runs: list[dict[str, Any]],
             directory: Path = BENCH_DIR) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"speed-{label}.json"
    data = {
        "label": label, "title": title, "note": note, "command": command,
        "date": time.strftime("%Y-%m-%d"), "machine": machine(), "commit": git_rev(),
        "params": asdict(p), "runs": runs,
    }
    path.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
    return path


INTRO = """# Benchmarks

## Offline speed

How long Incanta takes from the moment you stop talking to what you see and
hear: the first action, the first audio of the reply, and the end of the
task. Each test runs offline through the real agent loop, router, tool
registry, safety checks and latency clock, with stand-ins for speech to text,
the model, the speech engine and the app, so anyone can rerun it:

```sh
incanta bench speed                        # the tables below, on your machine
incanta bench speed --ttft-ms 0 --tps 0    # Incanta's own overhead, model time removed
incanta bench speed --render               # rebuild this page from benchmarks/
```

Every number on this page comes from the raw runs in [`benchmarks/`](benchmarks/)
(every run, every mark); `incanta bench speed --render` writes this file from them.

Columns, in ms from the end of speech:

- **action**: the first input reached the app (a D-Bus call, an accessibility action or a pointer event).
- **first audio**: the reply started playing.
- **done**: the agent finished the turn.
- **model calls** per run, **tokens in** (prompt and tool schemas sent to the model, estimated at 4 characters a token, plus about 1100 per screenshot), **screenshots** sent to the model, and **success** (the expected tools ran and a reply was spoken).

Scenarios:

{scenarios}
"""


def render(directory: Path = BENCH_DIR, out: Path = REPORT) -> str:
    files = sorted(directory.glob("speed-*.json"), key=lambda f: (json.loads(f.read_text()).get("order", 50), f.name))
    scen = "\n".join(f"- `{s.name}` ({s.channel}): {s.about}. Says \"{s.utterance}\"." for s in SCENARIOS)
    parts = [INTRO.format(scenarios=scen).rstrip()]
    for f in files:
        data = json.loads(f.read_text())
        rows = summarize_runs(data["runs"])
        rel = f.relative_to(out.parent) if f.is_relative_to(out.parent) else f
        parts.append(f"### {data.get('title') or data['label']}")
        if data.get("note"):
            parts.append(data["note"])
        parts.append(f"`{data.get('command', 'incanta bench speed')}`: {params_line(data['params'])}. "
                     f"{data.get('machine', '')}, {data.get('date', '')}"
                     f"{', commit ' + data['commit'] if data.get('commit') else ''}. Raw: [`{f.name}`]({rel}).")
        parts.append(markdown_table(rows))
        cmp_ = _compare(rows)
        if cmp_:
            parts.append(cmp_)
    text = "\n\n".join(parts) + "\n"
    out.write_text(text, encoding="utf-8")
    return text


def _compare(rows: list[dict[str, Any]]) -> str:
    by = {r["scenario"]: r for r in rows}
    lines = []
    if "click" in by and "pixels" in by and by["click"]["done"][0] and by["pixels"]["done"][0]:
        a, b = by["click"], by["pixels"]
        lines.append(f"- The same click by element instead of by pixels: done p50 {b['done'][0]:.0f} → {a['done'][0]:.0f} ms, "
                     f"{b['model calls']:g} → {a['model calls']:g} model calls, {b['tokens in']} → {a['tokens in']} tokens in.")
    if "compound" in by and by["compound"]["done"][0] is not None:
        c = by["compound"]
        lines.append(f"- Two intents in one sentence with no model call: both done p50 {c['done'][0]:.0f} ms after the end of speech.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _measuring_args(argv: list[str]) -> list[str]:
    """The arguments that change the numbers (not where they are saved or how they are titled)."""
    out, skip = [], False
    for a in argv:
        if skip:
            skip = False
            continue
        name = a.split("=", 1)[0]
        if name in ("--label", "--title", "--note", "--order", "--dir"):
            skip = "=" not in a
            continue
        out.append(a)
    return out


def main(argv: list[str] | None = None) -> int:
    d = Params()
    ap = argparse.ArgumentParser(prog="incanta bench speed", description="Offline speed benchmark (no model, no network, no real input).")
    ap.add_argument("--runs", type=int, default=d.runs)
    ap.add_argument("--seed", type=int, default=d.seed)
    for name in ("stt_ms", "ttft_ms", "tps", "vision_ms", "tts_ms", "ack_ms", "react_ms", "capture_ms", "system_ms", "jitter"):
        ap.add_argument("--" + name.replace("_", "-"), type=float, default=getattr(d, name), dest=name)
    ap.add_argument("--scenario", action="append", choices=[s.name for s in SCENARIOS], help="only these scenarios")
    ap.add_argument("--label", help="save raw runs to benchmarks/speed-LABEL.json")
    ap.add_argument("--title", default="", help="section title in BENCHMARKS.md")
    ap.add_argument("--note", default="", help="one paragraph explaining the run")
    ap.add_argument("--order", type=int, default=50, help="section order in BENCHMARKS.md")
    ap.add_argument("--dir", type=Path, default=BENCH_DIR, help="raw runs directory")
    ap.add_argument("--render", action="store_true", help="rebuild BENCHMARKS.md from the raw runs and exit")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv or [])

    if args.render:
        render(args.dir, args.dir.parent / "BENCHMARKS.md")
        print(f"wrote {args.dir.parent / 'BENCHMARKS.md'}")
        return 0
    p = Params(runs=args.runs, seed=args.seed, **{k: getattr(args, k) for k in (
        "stt_ms", "ttft_ms", "tps", "vision_ms", "tts_ms", "ack_ms", "react_ms", "capture_ms", "system_ms", "jitter")})
    import logging

    logging.getLogger("incanta").setLevel(logging.WARNING)
    runs = asyncio.run(run_all(p, args.scenario))
    rows = summarize_runs(runs)
    if args.json:
        print(json.dumps(rows, indent=1))
    else:
        print(f"{params_line(asdict(p))}.\n")
        print(text_table(rows))
    if args.label:
        cmd = shlex.join(["incanta", "bench", "speed", *_measuring_args(argv or [])])
        path = save_raw(args.label, args.title, args.note, cmd.strip(), p, runs, args.dir)
        data = json.loads(path.read_text())
        data["order"] = args.order
        path.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
        print(f"\nraw runs: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
