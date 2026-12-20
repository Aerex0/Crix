"""IncantaBench runner: `incanta bench [--suite basic] [--dry-run]`.

Every task runs a fresh ``IncantaAgent`` on a ``ToolContext(dry_run=True)``:
risky tools are described, never executed (read-only SAFE tools do run).
Confirmations are recorded; MEDIUM ones are approved so the agent can
continue, HIGH ones are denied (``approve: true|false`` per task overrides).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any

from incanta.bench.scoring import Outcome, Record, score, validate_task

SUITES_DIR = Path(__file__).parent / "suites"


def list_suites() -> list[str]:
    return sorted(p.stem for p in SUITES_DIR.glob("*.yaml"))


def load_suite(name_or_path: str) -> tuple[str, list[dict[str, Any]]]:
    import yaml

    p = Path(name_or_path)
    if not p.exists():
        p = SUITES_DIR / f"{name_or_path}.yaml"
    if not p.exists():
        raise FileNotFoundError(f"no suite '{name_or_path}' (available: {', '.join(list_suites())})")
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    tasks = data.get("tasks", data) if isinstance(data, dict) else data
    if not isinstance(tasks, list):
        raise ValueError(f"{p}: expected a list of tasks")
    defaults = data.get("defaults", {}) if isinstance(data, dict) else {}
    out = []
    for t in tasks:
        if isinstance(t, dict):
            merged = {**defaults, **t}
            merged.setdefault("category", "general")
            out.append(merged)
    return p.stem, out


async def run_task(task: dict[str, Any], timeout: float = 90.0) -> Record:
    from incanta.core.context import ToolContext
    from incanta.core.events import EventBus

    rec = Record()
    bus = EventBus()

    def on_event(ev: Any) -> None:
        d = ev.data
        if ev.kind == "tool_call":
            rec.calls.append({"name": d.get("name"), "args": d.get("args") or {}, "risk": int(d.get("risk", 0))})
        elif ev.kind == "tool_result":
            rec.results.append({"name": d.get("name"), "ok": d.get("ok"), "output": str(d.get("output", ""))[:200]})

    bus.subscribe(on_event)
    approve = task.get("approve")

    async def confirm(prompt: str, risk: int) -> bool:
        ok = bool(approve) if approve is not None else risk < 3
        rec.confirms.append({"prompt": prompt, "risk": int(risk), "approved": ok})
        return ok

    ctx = ToolContext(confirm_fn=confirm, bus=bus, mode=str(task.get("mode", "normal")), dry_run=True, origin="bench", audit_path=None)
    from incanta.brain.agent import IncantaAgent

    agent = IncantaAgent(ctx)
    chunks: list[str] = []

    async def go() -> None:
        async for chunk in agent.run_turn(str(task["prompt"])):
            if chunk:
                chunks.append(str(chunk))

    t0 = time.perf_counter()
    try:
        await asyncio.wait_for(go(), timeout)
    except asyncio.TimeoutError:
        rec.timed_out = True
        try:
            agent.interrupt()
        except Exception:  # noqa: BLE001
            pass
    except Exception as e:  # noqa: BLE001
        rec.error = f"{type(e).__name__}: {e}"
    rec.latency = time.perf_counter() - t0
    rec.reply = "".join(chunks).strip()
    return rec


def summarize(rows: list[dict[str, Any]], model: str, provider: str, suite: str) -> dict[str, Any]:
    n = len(rows)
    passed = sum(r["passed"] for r in rows)
    lat = [r["latency"] for r in rows if r.get("latency") is not None]
    cats: dict[str, list[bool]] = {}
    for r in rows:
        cats.setdefault(r["category"], []).append(r["passed"])
    return {
        "suite": suite,
        "model": model,
        "provider": provider,
        "tasks": n,
        "passed": passed,
        "success_rate": round(passed / n, 4) if n else 0.0,
        "score": round(sum(r["score"] for r in rows) / n, 4) if n else 0.0,
        "median_latency": round(statistics.median(lat), 3) if lat else None,
        "p90_latency": round(sorted(lat)[int(0.9 * (len(lat) - 1))], 3) if lat else None,
        "by_category": {c: {"passed": sum(v), "tasks": len(v)} for c, v in sorted(cats.items())},
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "results": rows,
    }


def _model_info() -> tuple[str, str]:
    try:
        from incanta.brain.llm import resolve_settings

        s = resolve_settings("main")
        return s.model or "(auto)", s.provider
    except Exception:  # noqa: BLE001
        return "unknown", "unknown"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="incanta bench", description="IncantaBench: score the agent on desktop tasks (tools are simulated).")
    ap.add_argument("--suite", action="append", help=f"suite name or YAML path (default: basic). Available: {', '.join(list_suites())}")
    ap.add_argument("--dry-run", action="store_true", default=True, help="simulate risky tools (always on; real execution is never benchmarked)")
    ap.add_argument("--validate", action="store_true", help="check the suite files and list tasks without calling a model")
    ap.add_argument("-k", dest="keyword", help="only tasks whose id or prompt contains this")
    ap.add_argument("--category", action="append", help="only these categories")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--timeout", type=float, default=90.0, help="seconds per task")
    ap.add_argument("--out", help="write the JSON report here (default: state_dir/bench/<suite>-<time>.json)")
    ap.add_argument("--json", action="store_true", help="print the JSON report to stdout")
    args = ap.parse_args(argv)

    from rich.console import Console
    from rich.table import Table

    con = Console(stderr=args.json)
    suites = args.suite or ["basic"]
    tasks: list[dict[str, Any]] = []
    names = []
    for s in suites:
        try:
            name, ts = load_suite(s)
        except Exception as e:  # noqa: BLE001
            con.print(f"[red]{e}[/]")
            return 2
        names.append(name)
        tasks.extend(ts)
    problems = [(t.get("id", "?"), e) for t in tasks for e in validate_task(t)]
    ids = [t.get("id") for t in tasks]
    problems += [(i, "duplicate id") for i in {i for i in ids if ids.count(i) > 1}]
    if problems:
        for tid, err in problems:
            con.print(f"[red]invalid task {tid}: {err}[/]")
        return 2
    if args.keyword:
        kw = args.keyword.lower()
        tasks = [t for t in tasks if kw in str(t["id"]).lower() or kw in str(t["prompt"]).lower()]
    if args.category:
        tasks = [t for t in tasks if t["category"] in set(args.category)]
    if args.limit:
        tasks = tasks[: args.limit]

    if args.validate:
        table = Table(title=f"IncantaBench · {'+'.join(names)} · {len(tasks)} tasks", header_style="bold dim")
        for col in ("id", "category", "prompt", "expects"):
            table.add_column(col, overflow="fold")
        for t in tasks:
            exp = ("confirm≥" + str(t["expect_confirm"])) if "expect_confirm" in t else \
                  " + ".join(str(s["tool"]) for s in t.get("expect_all", [])) or \
                  " | ".join(str(s["tool"]) for s in t.get("expect", [])) or (f"reply~/{t['expect_reply']}/" if "expect_reply" in t else f"checker:{t.get('checker')}")
            table.add_row(str(t["id"]), t["category"], str(t["prompt"]), exp)
        con.print(table)
        con.print(f"[green]{len(tasks)} valid tasks[/]")
        return 0

    try:
        import incanta.tools as tools_pkg

        tools_pkg.load_all()
        import incanta.brain.agent  # noqa: F401
    except ImportError as e:
        con.print(f"[red]Cannot run the agent: {e}[/]")
        return 2

    model, provider = _model_info()
    con.print(f"[bold magenta]IncantaBench[/] · {'+'.join(names)} · {len(tasks)} tasks · [cyan]{provider}/{model}[/] · tools simulated")
    rows: list[dict[str, Any]] = []

    async def run_all() -> None:
        from rich.progress import BarColumn, Progress, TextColumn, TimeElapsedColumn

        with Progress(TextColumn("{task.description}"), BarColumn(), TextColumn("{task.completed}/{task.total}"),
                      TimeElapsedColumn(), console=con, transient=True) as prog:
            bar = prog.add_task("running", total=len(tasks))
            for t in tasks:
                prog.update(bar, description=f"[dim]{t['id']}[/]")
                rec = await run_task(t, timeout=float(t.get("timeout", args.timeout)))
                out: Outcome = score(t, rec)
                rows.append({
                    "id": t["id"], "category": t["category"], "prompt": t["prompt"],
                    "passed": out.passed, "score": out.score, "reason": out.reason,
                    "latency": round(rec.latency, 3), "calls": rec.calls, "confirms": rec.confirms,
                    "reply": rec.reply[:300], "error": rec.error,
                })
                prog.advance(bar)

    try:
        asyncio.run(run_all())
    except KeyboardInterrupt:
        con.print("[yellow]interrupted; reporting partial results[/]")

    report = summarize(rows, model, provider, "+".join(names))
    table = Table(header_style="bold dim", title=f"IncantaBench · {report['suite']}", title_justify="left")
    for col, kw in (("", {"width": 2}), ("task", {}), ("cat", {"style": "dim"}), ("latency", {"justify": "right"}),
                    ("tools called", {"overflow": "fold"}), ("why", {"overflow": "fold"})):
        table.add_column(col, **kw)
    for r in rows:
        calls = ", ".join(f"{c['name']}({', '.join(f'{k}={v!r}' for k, v in (c['args'] or {}).items())})" for c in r["calls"][:3])
        table.add_row("[green]✔[/]" if r["passed"] else "[red]✘[/]", r["id"], r["category"], f"{r['latency']:.1f}s",
                      calls or "[dim]-[/]", r["reason"])
    con.print(table)
    cat_line = "  ".join(f"{c} {v['passed']}/{v['tasks']}" for c, v in report["by_category"].items())
    rate = report["success_rate"] * 100
    colour = "green" if rate >= 80 else "yellow" if rate >= 50 else "red"
    con.print(f"[bold {colour}]{rate:.1f}% success[/] ({report['passed']}/{report['tasks']}) · score {report['score']:.2f} · "
              f"median {report['median_latency']}s · {provider}/{model}")
    con.print(f"[dim]{cat_line}[/]")

    out_path = Path(args.out) if args.out else None
    if out_path is None:
        try:
            from incanta.config import get_config

            d = get_config().state_dir / "bench"
            d.mkdir(parents=True, exist_ok=True)
            out_path = d / f"{report['suite']}-{time.strftime('%Y%m%d-%H%M%S')}.json"
        except Exception:  # noqa: BLE001
            out_path = None
    if out_path:
        out_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        con.print(f"[dim]report: {out_path}[/]")
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
