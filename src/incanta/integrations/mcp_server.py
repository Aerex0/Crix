"""``incanta mcp``: expose Incanta's tools to any MCP client (Claude Code, Cursor, ...).

    incanta mcp                      # stdio (what Claude Code / Cursor launch)
    incanta mcp --http 8765          # streamable HTTP on 127.0.0.1:8765/mcp
    incanta mcp --list               # print the tools that would be exposed

Every call goes through ``REGISTRY.call`` with ``origin="mcp"``, so the safety
policy and the audit log apply. Confirmations pop up on the desktop
(notify-send with Allow/Deny actions, or zenity) and race the shared
``BROKER`` (overlay / web UI / phone can answer too). No answer = deny.

Config ``[mcp_server]``:
  allow_categories = []        # empty = all categories
  deny_tools = ["run_command"] # never exposed
  include_proxied = false      # re-export tools from [[mcp.servers]] (off: avoids loops)
  safety_mode = ""             # override safety.mode for MCP clients ("careful" recommended)
  confirm = "notify"           # notify | zenity | deny | allow
  confirm_timeout = 60
  host = "127.0.0.1"
  token = ""                   # HTTP only: require "Authorization: Bearer <token>" (or $INCANTA_MCP_TOKEN)
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import logging
import os
import shutil
import sys
from typing import Any

from incanta import __version__
from incanta.config import get_config

log = logging.getLogger("incanta.mcp")

INSTRUCTIONS = (
    "Incanta controls the user's Linux desktop: windows, apps, keyboard/mouse, screen reading, audio, media, "
    "files, system settings, web, reminders and memory. Prefer specific tools over run_command. "
    "Risky actions show the user an Allow/Deny prompt on their desktop; if a call returns 'Cancelled', "
    "the user declined - do not retry it."
)


# ---------------------------------------------------------------------------
# Confirmation: desktop prompt racing the BROKER
# ---------------------------------------------------------------------------

RISK_NAME = {0: "safe", 1: "low", 2: "medium", 3: "high"}


async def _notify_prompt(prompt: str, risk: int, timeout: float) -> bool | None:
    exe = shutil.which("notify-send")
    if not exe:
        return None
    proc = await asyncio.create_subprocess_exec(
        exe, "-a", "Incanta", "-u", "critical", "-t", str(int(timeout * 1000)), "-i", "dialog-warning",
        "--action=allow=Allow", "--action=deny=Deny", "--wait",
        f"An MCP client wants Incanta to act ({RISK_NAME.get(risk, risk)} risk)", prompt,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return False
    except asyncio.CancelledError:
        proc.kill()
        raise
    if proc.returncode != 0 and b"action" in (err or b"").lower():
        return None  # notify-send too old for --action
    answer = (out or b"").decode().strip().splitlines()
    if not answer:
        return None  # dismissed or daemon without actions: let the other surfaces answer
    return answer[-1] == "allow"


async def _zenity_prompt(prompt: str, risk: int, timeout: float) -> bool | None:
    exe = shutil.which("zenity")
    if not exe:
        return None
    proc = await asyncio.create_subprocess_exec(
        exe, "--question", "--title=Incanta", f"--timeout={int(timeout)}", "--ok-label=Allow", "--cancel-label=Deny",
        f"--text=An MCP client wants Incanta to ({RISK_NAME.get(risk, risk)} risk):\n\n{prompt}",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        rc = await asyncio.wait_for(proc.wait(), timeout + 2)
    except asyncio.TimeoutError:
        proc.kill()
        return False
    except asyncio.CancelledError:
        proc.kill()
        raise
    return rc == 0


async def mcp_confirm(prompt: str, risk: int) -> bool:
    from incanta.core.confirm import BROKER

    cfg = get_config()
    method = str(cfg.get("mcp_server.confirm", "notify")).lower()
    timeout = float(cfg.get("mcp_server.confirm_timeout", 60))
    if method == "allow":
        return True
    if method == "deny":
        return False
    dialog = _zenity_prompt if method == "zenity" or not shutil.which("notify-send") else _notify_prompt
    tasks = {asyncio.ensure_future(dialog(prompt, risk, timeout)), asyncio.ensure_future(BROKER.wait(prompt, risk, timeout))}
    try:
        while tasks:
            done, tasks = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                res = t.result() if not t.cancelled() and t.exception() is None else None
                if res is not None:
                    return bool(res)
        return False
    finally:
        for t in tasks:
            t.cancel()


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------


def exposed_tools() -> list[Any]:
    from incanta.core.tools import REGISTRY

    cfg = get_config()
    allow = set(cfg.get("mcp_server.allow_categories", []) or [])
    deny = set(cfg.get("mcp_server.deny_tools", []) or [])
    proxied = bool(cfg.get("mcp_server.include_proxied", False))
    out = []
    for spec in REGISTRY.all():
        if spec.name in deny:
            continue
        if allow and spec.category not in allow:
            continue
        if spec.category == "mcp" and not proxied:
            continue
        out.append(spec)
    return out


def build_server(ctx: Any = None) -> Any:
    """Create the low-level MCP ``Server`` over the current REGISTRY."""
    import mcp.types as types
    from mcp.server.lowlevel import Server

    from incanta.core.context import ToolContext
    from incanta.core.tools import REGISTRY, Risk

    cfg = get_config()
    if ctx is None:
        kw: dict[str, Any] = {}
        if cfg.get("mcp_server.safety_mode"):
            kw["mode"] = cfg.get("mcp_server.safety_mode")
        ctx = ToolContext.from_config(confirm_fn=mcp_confirm, origin="mcp", **kw)

    server: Server = Server("incanta", version=__version__, instructions=INSTRUCTIONS)

    @server.list_tools()
    async def _list() -> list[types.Tool]:
        tools = []
        for spec in exposed_tools():
            ann = types.ToolAnnotations(
                title=spec.name.replace("_", " "),
                readOnlyHint=spec.risk == Risk.SAFE,
                destructiveHint=spec.risk >= Risk.HIGH,
                openWorldHint=spec.category in ("web", "mcp"),
            )
            tools.append(types.Tool(name=spec.name, description=spec.description or spec.name,
                                    inputSchema=spec.parameters, annotations=ann))
        return tools

    @server.call_tool(validate_input=False)
    async def _call(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        allowed = {s.name for s in exposed_tools()}
        if name not in allowed:
            return types.CallToolResult(content=[types.TextContent(type="text", text=f"Tool '{name}' is not exposed.")], isError=True)
        res = await REGISTRY.call(name, arguments or {}, ctx)
        content: list[Any] = [types.TextContent(type="text", text=res.output or ("ok" if res.ok else "failed"))]
        if res.image:
            content.append(types.ImageContent(type="image", data=base64.b64encode(res.image).decode(), mimeType="image/png"))
        return types.CallToolResult(content=content, isError=not res.ok)

    return server


async def serve_stdio(server: Any) -> None:
    from mcp.server.stdio import stdio_server

    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


async def serve_http(server: Any, host: str, port: int, token: str = "") -> None:
    import contextlib

    import uvicorn
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Mount

    manager = StreamableHTTPSessionManager(app=server, stateless=True)

    async def handle(scope: Any, receive: Any, send: Any) -> None:
        if token:
            headers = dict(scope.get("headers") or [])
            if headers.get(b"authorization", b"").decode() != f"Bearer {token}":
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
        await manager.handle_request(scope, receive, send)

    @contextlib.asynccontextmanager
    async def lifespan(app: Any):
        async with manager.run():
            yield

    app = Starlette(routes=[Mount("/mcp", app=handle)], lifespan=lifespan)
    print(f"Incanta MCP server on http://{host}:{port}/mcp", file=sys.stderr)
    await uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning")).serve()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="incanta mcp", description="Serve Incanta tools over MCP.")
    p.add_argument("--http", type=int, metavar="PORT", help="serve streamable HTTP on this port instead of stdio")
    p.add_argument("--host", default=None)
    p.add_argument("--list", action="store_true", help="list exposed tools and exit")
    p.add_argument("--with-mcp-servers", action="store_true", help="also start [[mcp.servers]] and re-export them")
    args = p.parse_args([a for a in (argv or []) if a != "mcp"])

    # stdout belongs to the protocol in stdio mode: log to stderr only.
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format="incanta-mcp %(levelname)s %(name)s: %(message)s")

    from incanta.tools import load_all

    load_all()
    cfg = get_config()
    if args.list:
        for s in exposed_tools():
            print(f"{s.name:32} {['SAFE', 'LOW', 'MEDIUM', 'HIGH'][int(s.risk)]:6} {s.category:12} {s.description.splitlines()[0][:70]}")
        return 0

    async def run() -> None:
        client_started = False
        if args.with_mcp_servers:
            cfg.set("mcp_server.include_proxied", True)
            from incanta.integrations import mcp_client

            await mcp_client.start_all()
            client_started = True
        server = build_server()
        try:
            if args.http:
                token = cfg.get("mcp_server.token", "") or os.environ.get("INCANTA_MCP_TOKEN", "")
                await serve_http(server, args.host or cfg.get("mcp_server.host", "127.0.0.1"), args.http, token)
            else:
                await serve_stdio(server)
        finally:
            if client_started:
                from incanta.integrations import mcp_client

                await mcp_client.stop_all()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
