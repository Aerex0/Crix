"""``incanta`` command line.

    incanta                  same as `incanta run` (voice assistant)
    incanta chat             text REPL with streaming replies and tool calls
    incanta do "text"        one command, then exit
    incanta models           list / pick LLM models (free ones first)
    incanta tools            list registered tools
    incanta config           show the resolved configuration
    incanta serve | overlay | mcp | doctor | bench | undo | skills | privacy

Global flags (anywhere on the line): --provider, --model, --mode, --dry-run, -v.
Subcommands live in other modules and expose ``main(argv) -> int``.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import logging
import os
import signal
import sys
import uuid
from typing import Any

from incanta.core.shutdown import exit_now_if_stuck, run_bounded

# command → (module, help). Module "" means handled here.
COMMANDS: dict[str, tuple[str, str]] = {
    "run": ("incanta.voice.runtime", "start the voice assistant (default)"),
    "chat": ("", "text chat in the terminal"),
    "do": ("", 'run one command, e.g. incanta do "mute"'),
    "models": ("incanta.brain.models", "list or pick LLM models"),
    "serve": ("incanta.ui.server", "web dashboard and phone remote"),
    "overlay": ("incanta.ui.overlay", "floating status orb"),
    "service": ("incanta.service", "run in the background: install | status | stop | logs"),
    "mcp": ("incanta.integrations.mcp_server", "expose Incanta tools over MCP"),
    "doctor": ("incanta.doctor", "check the setup and suggest fixes"),
    "bench": ("incanta.bench", "run the IncantaBench task suite"),
    "capture": ("incanta.perception.capture.cli", "screen frames: probe, grant once, measure"),
    "replay": ("incanta.core.clock", "latency timeline of a recorded session"),
    "undo": ("incanta.safety.undo", "revert recent actions"),
    "skills": ("incanta.skills.cli", "manage skills"),
    "macros": ("incanta.skills.cli", "record and replay macros"),
    "routines": ("incanta.skills.cli", "scheduled routines"),
    "privacy": ("incanta.safety.privacy", "who may see your screen: show | reset"),
    "maps": ("incanta.skills.appmaps", "learned app paths: list | show | forget | match"),
    "ptt": ("incanta.voice.ptt", "push-to-talk: toggle | start | stop | dictate"),
    "tools": ("", "list registered tools"),
    "config": ("", "print the resolved config"),
}


def _global_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="incanta",
        description="Incanta: talk to your Linux computer; it does the work.",
        epilog="Commands:\n" + "\n".join(f"  {k:<9} {v[1]}" for k, v in COMMANDS.items()),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        add_help=False,
    )
    p.add_argument("-h", "--help", action="store_true")
    p.add_argument("--version", action="store_true")
    p.add_argument("--provider", help="LLM provider (opencode, opencode-go, openrouter, gemini, ollama, ...)")
    p.add_argument("--model", help='LLM model id, or "auto"')
    p.add_argument("--mode", choices=["careful", "normal", "trusted"], help="safety mode")
    p.add_argument("--dry-run", action="store_true", help="describe actions instead of doing them")
    p.add_argument("-v", "--verbose", action="count", default=0)
    return p


def _apply_globals(ns: argparse.Namespace) -> None:
    from incanta.config import get_config

    cfg = get_config()
    if ns.provider:
        cfg.set("llm.provider", ns.provider)
        if not ns.model:
            cfg.set("llm.model", "")
    if ns.model:
        cfg.set("llm.model", ns.model)
    if ns.mode:
        cfg.set("safety.mode", ns.mode)
    if ns.dry_run:
        cfg.set("safety.dry_run", True)
    level = logging.WARNING - 10 * min(ns.verbose, 2)
    logging.basicConfig(level=level, format="%(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "openai", "httpcore"):
        logging.getLogger(noisy).setLevel(max(level, logging.WARNING))


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = _global_parser()
    ns, rest = parser.parse_known_args(argv)
    if ns.version:
        from incanta import __version__

        print(f"incanta {__version__}")
        return 0
    cmd = rest.pop(0) if rest and not rest[0].startswith("-") else "run"
    if ns.help and cmd == "run" and "run" not in argv:
        parser.print_help()
        return 0
    if ns.help:
        rest.append("--help")
    if cmd not in COMMANDS:
        print(f"incanta: unknown command '{cmd}'. Try `incanta --help`.", file=sys.stderr)
        return 2
    _apply_globals(ns)
    module, _ = COMMANDS[cmd]
    local = {"chat": cmd_chat, "do": cmd_do, "tools": cmd_tools, "config": cmd_config}
    try:
        if not module:
            code = local[cmd](rest)
        else:
            if module == "incanta.skills.cli":
                rest = [cmd, *rest]  # skills.cli takes the group name first
            code = _run_module(cmd, module, rest)
    except KeyboardInterrupt:
        code = 130
    exit_now_if_stuck(code)
    return code


def _run_module(cmd: str, module: str, argv: list[str]) -> int:
    try:
        mod = importlib.import_module(module)
    except ModuleNotFoundError as e:
        missing = e.name or module
        if missing == module or module.startswith(missing + ".") or missing.startswith("incanta"):
            print(f"`incanta {cmd}` is not available in this build yet ({module} is missing).", file=sys.stderr)
        else:
            print(f"`incanta {cmd}` needs the Python package '{missing}'. Install extras, e.g. `uv sync --extra all`.", file=sys.stderr)
        return 1
    entry = getattr(mod, "main", None)
    if entry is None:
        print(f"{module} has no main(argv).", file=sys.stderr)
        return 1
    result = entry(argv)
    if asyncio.iscoroutine(result):
        result = run_bounded(result)
    return int(result or 0)


# ---------------------------------------------------------------------------
# Terminal I/O shared by chat and do
# ---------------------------------------------------------------------------


class StdinLines:
    """Non-blocking line reader on stdin, so prompts can race other answer sources."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[str | None] = asyncio.Queue()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._buf = b""

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        try:
            self._loop.add_reader(sys.stdin.fileno(), self._on_ready)
        except (NotImplementedError, ValueError, OSError):
            self._loop.run_in_executor(None, self._blocking_reader)

    def stop(self) -> None:
        if self._loop is not None:
            try:
                self._loop.remove_reader(sys.stdin.fileno())
            except (NotImplementedError, ValueError, OSError):
                pass

    def _on_ready(self) -> None:
        data = os.read(sys.stdin.fileno(), 4096)
        if not data:
            self.stop()
            self.queue.put_nowait(None)
            return
        self._buf += data
        while b"\n" in self._buf:
            line, self._buf = self._buf.split(b"\n", 1)
            self.queue.put_nowait(line.decode(errors="replace"))

    def _blocking_reader(self) -> None:
        assert self._loop is not None
        for line in sys.stdin:
            self._loop.call_soon_threadsafe(self.queue.put_nowait, line.rstrip("\n"))
        self._loop.call_soon_threadsafe(self.queue.put_nowait, None)

    async def readline(self) -> str | None:
        return await self.queue.get()


_RISK = {0: "safe", 1: "low", 2: "medium", 3: "high"}


def _make_confirm(console: Any, lines: StdinLines | None, assume: bool | None) -> Any:
    """confirm_fn racing the terminal against BROKER (overlay, web, voice)."""
    from incanta.core.confirm import BROKER, parse_yes_no

    async def confirm(prompt: str, risk: int) -> bool:
        color = "red" if risk >= 3 else "yellow"
        console.print(f"[{color}]? Allow ({_RISK.get(risk, risk)} risk):[/] {prompt}  [dim]\\[y/n][/]")
        if assume is not None:
            console.print(f"[dim]  auto-answered {'yes' if assume else 'no'}[/]")
            return assume
        if lines is None:
            return await BROKER.wait(prompt, risk)

        async def from_terminal() -> bool:
            while True:
                line = await lines.readline()
                if line is None:
                    return False
                verdict = parse_yes_no(line)
                if verdict is not None:
                    return verdict
                console.print("[dim]  please answer yes or no[/]")

        term = asyncio.create_task(from_terminal())
        broker = asyncio.create_task(BROKER.wait(prompt, risk))
        done, pending = await asyncio.wait({term, broker}, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        BROKER.cancel_all()
        approved = bool(next(iter(done)).result())
        console.print(f"[dim]  {'approved' if approved else 'declined'}[/]")
        return approved

    return confirm


def _show_events(console: Any, verbose: bool) -> Any:
    from incanta.core.events import BUS

    def handler(ev: Any) -> None:
        d = ev.data
        if ev.kind == "tool_call":
            args = ", ".join(f"{k}={v!r}" for k, v in (d.get("args") or {}).items())
            console.print(f"  [cyan]→ {d.get('name')}[/]([dim]{args[:160]}[/])", highlight=False)
        elif ev.kind == "tool_result":
            mark = "[green]✓[/]" if d.get("ok") else "[red]✗[/]"
            out = str(d.get("output", "")).replace("\n", " ")
            console.print(f"    {mark} [dim]{out[: 300 if verbose else 120]}  ({d.get('elapsed', 0):.1f}s)[/]", highlight=False)
        elif ev.kind == "reply" and d.get("progress"):
            console.print(f"  [magenta]… {d.get('text')}[/]")

    return BUS.subscribe(handler, {"tool_call", "tool_result", "reply"})


def _make_agent(console: Any, lines: StdinLines | None, assume: bool | None) -> Any:
    from incanta.brain.agent import IncantaAgent
    from incanta.core.context import ToolContext
    from incanta.tools import FAILED, load_all

    load_all()
    if FAILED and logging.getLogger().level <= logging.INFO:
        for mod, err in FAILED.items():
            console.print(f"[dim]tool module {mod} unavailable: {err}[/]")
    ctx = ToolContext.from_config(confirm_fn=_make_confirm(console, lines, assume), origin="text")
    return IncantaAgent(ctx)


async def _print_turn(console: Any, agent: Any, text: str) -> None:
    agent.ctx.state["turn_id"] = "c" + uuid.uuid4().hex[:12]
    first = True
    async for chunk in agent.run_turn(text):
        prefix = "[bold green]incanta[/] " if first else ""
        console.print(prefix + chunk, highlight=False)
        first = False


# ---------------------------------------------------------------------------
# incanta chat
# ---------------------------------------------------------------------------


def cmd_chat(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="incanta chat", description="Text chat with Incanta. Ctrl+C interrupts a reply; Ctrl+D quits.")
    p.add_argument("--yes", action="store_true", help="approve every confirmation (careful!)")
    args = p.parse_args(argv)
    return run_bounded(_chat(args.yes))


def _start_session(agent: Any) -> Any:
    """Latency clock and kill switch for an interactive session; returns the switch (or None)."""
    try:
        from incanta.core.clock import install as install_clock

        install_clock(agent.ctx.bus, origin="text")
    except Exception as exc:  # noqa: BLE001
        log.debug("latency clock unavailable: %s", exc)
    try:
        from incanta.core import killswitch

        return killswitch.start(agent.ctx.bus, on_stop=agent.interrupt)
    except Exception as exc:  # noqa: BLE001 - chat works without stop keys (drive mode stays off)
        log.debug("kill switch unavailable: %s", exc)
        return None


async def _chat(assume_yes: bool) -> int:
    from rich.console import Console

    from incanta.brain.llm import get_llm

    console = Console()
    lines = StdinLines()
    lines.start()
    agent = _make_agent(console, lines, True if assume_yes else None)
    unsubscribe = _show_events(console, verbose=True)
    loop = asyncio.get_running_loop()
    try:
        loop.add_signal_handler(signal.SIGINT, agent.interrupt)
    except (NotImplementedError, RuntimeError):
        pass
    switch = _start_session(agent)
    llm = get_llm("main")
    console.print(f"[bold]Incanta[/] chat · {llm.settings.provider}/{llm.settings.model or 'default'} · mode {agent.ctx.mode}"
                  f"{' · DRY RUN' if agent.ctx.dry_run else ''}")
    console.print("[dim]Type a request. /reset clears history, /quit exits, Ctrl+C stops a reply.[/]")
    try:
        while True:
            console.print("[bold blue]you[/] ", end="")
            line = await lines.readline()
            if line is None:
                console.print()
                break
            text = line.strip()
            if not text:
                continue
            if text in {"/quit", "/exit", "exit", "quit"}:
                break
            if text == "/reset":
                agent.reset()
                console.print("[dim]history cleared[/]")
                continue
            await _print_turn(console, agent, text)
    finally:
        unsubscribe()
        lines.stop()
        if switch is not None:
            switch.disarm()
        try:
            loop.remove_signal_handler(signal.SIGINT)
        except (NotImplementedError, RuntimeError):
            pass
    return 0


# ---------------------------------------------------------------------------
# incanta do
# ---------------------------------------------------------------------------


def cmd_do(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="incanta do", description='Run one request, e.g. incanta do "what time is it"')
    p.add_argument("text", nargs="+")
    p.add_argument("--yes", action="store_true", help="approve confirmations without asking")
    p.add_argument("--quiet", "-q", action="store_true", help="only print the reply")
    args = p.parse_args(argv)
    return run_bounded(_do(" ".join(args.text), args.yes, args.quiet))


async def _do(text: str, assume_yes: bool, quiet: bool) -> int:
    from rich.console import Console

    console = Console()
    interactive = sys.stdin.isatty()
    lines = StdinLines() if interactive and not assume_yes else None
    if lines:
        lines.start()
    assume = True if assume_yes else (None if interactive else False)
    agent = _make_agent(console, lines, assume)
    unsubscribe = None if quiet else _show_events(console, verbose=False)
    try:
        await _print_turn(console, agent, text)
    finally:
        if unsubscribe:
            unsubscribe()
        if lines:
            lines.stop()
    return 0


# ---------------------------------------------------------------------------
# incanta tools / incanta config
# ---------------------------------------------------------------------------


def cmd_tools(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="incanta tools", description="List registered tools.")
    p.add_argument("--category", "-c")
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)

    import json

    from rich.console import Console
    from rich.table import Table

    from incanta.core.tools import REGISTRY
    from incanta.tools import FAILED, load_all

    load_all()
    specs = REGISTRY.all(categories={args.category} if args.category else None)
    if args.json:
        print(json.dumps([{"name": s.name, "category": s.category, "risk": s.risk.name.lower(), "description": s.description, "parameters": s.parameters} for s in specs], indent=2))
        return 0
    console = Console()
    table = Table(title=f"{len(specs)} tools")
    for col in ("category", "name", "risk", "description"):
        table.add_column(col)
    colors = {0: "green", 1: "cyan", 2: "yellow", 3: "red"}
    for s in specs:
        risk = f"[{colors[int(s.risk)]}]{s.risk.name.lower()}[/]"
        table.add_row(s.category, s.name + ("" if s.llm_visible else " [dim](hidden)[/]"), risk, s.description.splitlines()[0][:80])
    console.print(table)
    for mod, err in FAILED.items():
        console.print(f"[yellow]module {mod} not loaded:[/] {err}")
    return 0


def cmd_config(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="incanta config", description="Show the resolved configuration.")
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)

    import json

    from rich.console import Console

    from incanta.brain.llm import resolve_settings
    from incanta.config import CONFIG_DIR, get_config

    cfg = get_config()
    llm = {}
    for role in ("main", "vision", "fast"):
        s = resolve_settings(role)
        llm[role] = {"provider": s.provider, "model": s.model, "base_url": s.base_url,
                     "api_key": "set" if s.api_key != "not-needed" else "none", "fallbacks": s.fallbacks}
    info = {
        "config_file": str(cfg.path) if cfg.path else f"(none; create {CONFIG_DIR / 'config.toml'})",
        "data_dir": str(cfg.data_dir), "cache_dir": str(cfg.cache_dir), "state_dir": str(cfg.state_dir),
        "llm": llm, "safety": {"mode": cfg.get("safety.mode", "normal"), "dry_run": bool(cfg.get("safety.dry_run", False))},
        "config": _redact(cfg.data),
    }
    if args.json:
        print(json.dumps(info, indent=2, default=str))
        return 0
    console = Console()
    console.print(f"[bold]Config file:[/] {info['config_file']}")
    for key in ("data_dir", "cache_dir", "state_dir"):
        console.print(f"[bold]{key}:[/] {info[key]}")
    for role, s in llm.items():
        console.print(f"[bold]llm.{role}:[/] {s['provider']} / {s['model'] or '(default)'}  key={s['api_key']}  {s['base_url']}")
    console.print(f"[bold]safety:[/] {info['safety']}")
    console.print_json(json.dumps(info["config"], default=str))
    return 0


def _redact(data: Any) -> Any:
    if isinstance(data, dict):
        return {k: ("***" if any(w in k.lower() for w in ("key", "token", "secret", "password")) and isinstance(v, str) and v else _redact(v)) for k, v in data.items()}
    if isinstance(data, list):
        return [_redact(v) for v in data]
    return data


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
