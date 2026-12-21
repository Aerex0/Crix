"""Use any MCP server's tools from Incanta (GitHub, Home Assistant, Spotify, Notion, ...).

Config::

    [[mcp.servers]]
    name = "github"
    command = "npx"
    args = ["-y", "@modelcontextprotocol/server-github"]
    env = { GITHUB_PERSONAL_ACCESS_TOKEN = "${GITHUB_TOKEN}" }   # ${VAR} expands from the environment
    risk = "medium"                     # default risk for its tools
    tool_risk = { search_repositories = "safe", create_issue = "medium" }
    include = []                        # only these tools (empty = all)
    exclude = ["delete_repository"]
    autostart = true                    # start in start_all(); false = start on first use

    [[mcp.servers]]
    name = "hass"
    url = "http://homeassistant.local:8123/mcp_server/sse"   # streamable HTTP (or .../sse)
    headers = { Authorization = "Bearer ${HASS_TOKEN}" }

Each remote tool is registered as ``<server>__<tool>`` (category ``"mcp"``).
Tool lists are cached in ``<cache_dir>/mcp_tools.json`` so proxies exist even
before a server is started; the first call starts it lazily.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any

from incanta.config import get_config
from incanta.core.tools import REGISTRY, Risk, ToolResult, ToolSpec

log = logging.getLogger("incanta.mcp_client")

RISKS = {"safe": Risk.SAFE, "low": Risk.LOW, "medium": Risk.MEDIUM, "high": Risk.HIGH}
_ENV = re.compile(r"\$\{(\w+)\}")


def _expand(v: Any) -> Any:
    if isinstance(v, str):
        return _ENV.sub(lambda m: os.environ.get(m.group(1), ""), v)
    if isinstance(v, dict):
        return {k: _expand(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_expand(x) for x in v]
    return v


def _risk(v: Any, default: Risk = Risk.MEDIUM) -> Risk:
    if isinstance(v, int):
        return Risk(max(0, min(3, v)))
    return RISKS.get(str(v).lower(), default)


def tool_name(server: str, tool: str) -> str:
    name = re.sub(r"[^A-Za-z0-9_-]", "_", f"{server}__{tool}")
    return name[:64]


@dataclass
class ServerConfig:
    name: str
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    risk: Risk = Risk.MEDIUM
    tool_risk: dict[str, Risk] = field(default_factory=dict)
    include: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    autostart: bool = True
    timeout: float = 120.0
    cwd: str | None = None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ServerConfig":
        d = _expand(d)
        return cls(
            name=re.sub(r"[^A-Za-z0-9_-]", "_", str(d["name"])),
            command=str(d.get("command", "")),
            args=[str(a) for a in d.get("args", [])],
            env={str(k): str(v) for k, v in (d.get("env") or {}).items()},
            url=str(d.get("url", "")),
            headers={str(k): str(v) for k, v in (d.get("headers") or {}).items()},
            risk=_risk(d.get("risk", "medium")),
            tool_risk={k: _risk(v) for k, v in (d.get("tool_risk") or {}).items()},
            include=list(d.get("include") or []),
            exclude=list(d.get("exclude") or []),
            autostart=bool(d.get("autostart", True)),
            timeout=float(d.get("timeout", 120)),
            cwd=d.get("cwd"),
        )

    def wants(self, tool: str) -> bool:
        if self.include and tool not in self.include:
            return False
        return tool not in self.exclude


def configured_servers() -> list[ServerConfig]:
    out = []
    for d in get_config().get("mcp.servers", []) or []:
        if not isinstance(d, dict) or not d.get("name") or d.get("enabled", True) is False:
            continue
        if not d.get("command") and not d.get("url"):
            log.warning("mcp server %s has neither command nor url", d.get("name"))
            continue
        out.append(ServerConfig.from_dict(d))
    return out


# ---------------------------------------------------------------------------
# Connection: one background task owns the transport + session contexts
# ---------------------------------------------------------------------------


class Connection:
    def __init__(self, cfg: ServerConfig) -> None:
        self.cfg = cfg
        self.session: Any = None
        self.tools: list[dict[str, Any]] = []
        self.error: str = ""
        self._task: asyncio.Task | None = None
        self._ready: asyncio.Event | None = None
        self._stop: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock: asyncio.Lock | None = None

    @property
    def running(self) -> bool:
        try:
            same_loop = self._loop is asyncio.get_running_loop()
        except RuntimeError:
            same_loop = False
        return self.session is not None and self._task is not None and not self._task.done() and same_loop

    async def start(self, timeout: float = 30.0) -> None:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._loop is not loop:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self.running:
                return
            self._loop = loop
            self._ready, self._stop = asyncio.Event(), asyncio.Event()
            self.session, self.error = None, ""
            self._task = loop.create_task(self._run(), name=f"mcp-{self.cfg.name}")
            try:
                await asyncio.wait_for(self._ready.wait(), timeout)
            except asyncio.TimeoutError:
                self._task.cancel()
                raise RuntimeError(f"MCP server '{self.cfg.name}' did not start within {timeout:.0f}s")
            if self.session is None:
                raise RuntimeError(f"MCP server '{self.cfg.name}' failed: {self.error}")

    async def _run(self) -> None:
        from mcp import ClientSession

        assert self._ready is not None and self._stop is not None
        try:
            async with contextlib.AsyncExitStack() as stack:
                if self.cfg.url:
                    if self.cfg.url.rstrip("/").endswith("/sse"):
                        from mcp.client.sse import sse_client

                        read, write = await stack.enter_async_context(sse_client(self.cfg.url, headers=self.cfg.headers or None))
                    else:
                        from mcp.client.streamable_http import streamablehttp_client

                        read, write, _ = await stack.enter_async_context(
                            streamablehttp_client(self.cfg.url, headers=self.cfg.headers or None))
                else:
                    from mcp.client.stdio import StdioServerParameters, get_default_environment, stdio_client

                    env = {**get_default_environment(), **{k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")}, **self.cfg.env}
                    params = StdioServerParameters(command=self.cfg.command, args=self.cfg.args, env=env, cwd=self.cfg.cwd)
                    errlog = open(os.devnull, "w")  # noqa: SIM115 - server stderr is noise in a voice UI
                    stack.callback(errlog.close)
                    read, write = await stack.enter_async_context(stdio_client(params, errlog=errlog))
                session = await stack.enter_async_context(ClientSession(read, write))
                await session.initialize()
                listed = await session.list_tools()
                self.tools = [
                    {"name": t.name, "description": t.description or "", "inputSchema": t.inputSchema or {"type": "object", "properties": {}}}
                    for t in listed.tools
                ]
                self.session = session
                self._ready.set()
                await self._stop.wait()
        except asyncio.CancelledError:
            pass
        except BaseException as e:  # noqa: BLE001 - anyio wraps errors in ExceptionGroups
            self.error = _flatten(e)
            log.warning("mcp server %s stopped: %s", self.cfg.name, self.error)
        finally:
            self.session = None
            self._ready.set()

    async def call(self, tool: str, args: dict[str, Any]) -> ToolResult:
        if not self.running:
            await self.start()
        from datetime import timedelta

        res = await self.session.call_tool(tool, args, read_timeout_seconds=timedelta(seconds=self.cfg.timeout))
        return convert_result(res)

    async def stop(self) -> None:
        if self._stop is not None:
            self._stop.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self._task), 5)
            except (asyncio.TimeoutError, Exception):  # noqa: BLE001
                self._task.cancel()
        self.session = None


def _flatten(e: BaseException) -> str:
    if isinstance(e, BaseExceptionGroup):
        return "; ".join(_flatten(x) for x in e.exceptions)
    return f"{type(e).__name__}: {e}"


def convert_result(res: Any) -> ToolResult:
    texts: list[str] = []
    image: bytes | None = None
    for c in getattr(res, "content", []) or []:
        kind = getattr(c, "type", "")
        if kind == "text":
            texts.append(c.text)
        elif kind == "image" and image is None:
            try:
                image = base64.b64decode(c.data)
            except Exception:  # noqa: BLE001
                pass
        elif kind == "resource":
            r = getattr(c, "resource", None)
            if r is not None and getattr(r, "text", None):
                texts.append(r.text)
        elif kind == "resource_link":
            texts.append(f"[resource] {getattr(c, 'uri', '')}")
    structured = getattr(res, "structuredContent", None)
    if not texts and structured is not None:
        texts.append(json.dumps(structured, ensure_ascii=False)[:8000])
    out = "\n".join(texts).strip() or ("(no output)" if not image else "(image)")
    return ToolResult(ok=not getattr(res, "isError", False), output=out, data=structured, image=image)


# ---------------------------------------------------------------------------
# Manager + registry glue
# ---------------------------------------------------------------------------


class MCPManager:
    def __init__(self) -> None:
        self.connections: dict[str, Connection] = {}

    def connection(self, cfg: ServerConfig) -> Connection:
        conn = self.connections.get(cfg.name)
        if conn is None:
            conn = self.connections[cfg.name] = Connection(cfg)
        return conn

    def register(self, cfg: ServerConfig, tools: list[dict[str, Any]]) -> list[str]:
        # drop stale proxies for this server
        prefix = tool_name(cfg.name, "")
        for spec in list(REGISTRY.all()):
            if spec.category == "mcp" and spec.name.startswith(prefix):
                REGISTRY.unregister(spec.name)
        names = []
        for t in tools:
            if not cfg.wants(t["name"]):
                continue
            name = tool_name(cfg.name, t["name"])
            schema = dict(t.get("inputSchema") or {})
            schema.setdefault("type", "object")
            schema.setdefault("properties", {})
            REGISTRY.register(ToolSpec(
                name=name,
                description=f"[{cfg.name}] {(t.get('description') or t['name']).strip()[:1000]}",
                parameters=schema,
                func=_make_proxy(self, cfg, t["name"]),
                risk=cfg.tool_risk.get(t["name"], cfg.risk),
                category="mcp",
                wants_ctx=True,
            ))
            names.append(name)
        return names

    async def start(self, cfg: ServerConfig) -> list[str]:
        conn = self.connection(cfg)
        await conn.start()
        _save_cache(cfg.name, conn.tools)
        return self.register(cfg, conn.tools)

    async def stop_all(self) -> None:
        for conn in list(self.connections.values()):
            await conn.stop()


MANAGER = MCPManager()


def _make_proxy(manager: MCPManager, cfg: ServerConfig, remote: str):
    async def proxy(ctx: Any, **args: Any) -> ToolResult:
        conn = manager.connection(cfg)
        if not conn.running:
            await ctx.say(f"Starting {cfg.name}.") if ctx is not None and cfg.autostart is False else None
            await conn.start()
            _save_cache(cfg.name, conn.tools)
        return await conn.call(remote, args)

    proxy.__name__ = tool_name(cfg.name, remote)
    return proxy


def _cache_path():
    return get_config().cache_dir / "mcp_tools.json"


def _load_cache() -> dict[str, list[dict[str, Any]]]:
    try:
        return json.loads(_cache_path().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _save_cache(server: str, tools: list[dict[str, Any]]) -> None:
    data = _load_cache()
    data[server] = tools
    try:
        _cache_path().write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        pass


def register_cached() -> int:
    """Register proxies from the cached tool lists (no processes started)."""
    cache = _load_cache()
    n = 0
    for cfg in configured_servers():
        if cfg.name in cache:
            n += len(MANAGER.register(cfg, cache[cfg.name]))
    return n


async def start_all(timeout: float = 30.0) -> dict[str, str]:
    """Start every autostart server, refresh its tools. Returns {server: status}."""
    register_cached()
    status: dict[str, str] = {}

    async def one(cfg: ServerConfig) -> None:
        if not cfg.autostart:
            status[cfg.name] = "lazy"
            return
        try:
            names = await asyncio.wait_for(MANAGER.start(cfg), timeout)
            status[cfg.name] = f"{len(names)} tools"
        except Exception as e:  # noqa: BLE001
            status[cfg.name] = f"failed: {e}"
            log.warning("mcp server %s: %s", cfg.name, e)

    await asyncio.gather(*(one(c) for c in configured_servers()))
    return status


async def stop_all() -> None:
    await MANAGER.stop_all()


async def add_server(cfg: ServerConfig | dict[str, Any]) -> list[str]:
    """Start one server programmatically (tests, plugins) and register its tools."""
    if isinstance(cfg, dict):
        cfg = ServerConfig.from_dict(cfg)
    return await MANAGER.start(cfg)
