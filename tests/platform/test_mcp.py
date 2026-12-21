import sys
from pathlib import Path

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from incanta.config import get_config
from incanta.core.tools import REGISTRY, Risk, ToolResult, tool


@pytest.fixture
def fake_tools():
    @tool(name="zz_hello", category="zztest")
    def hello(name: str = "world") -> str:
        """Say hello."""
        return f"hello {name}"

    @tool(name="zz_shot", category="zztest")
    def shot() -> ToolResult:
        """Return an image."""
        return ToolResult(ok=True, output="screenshot", image=b"\x89PNG fake")

    @tool(name="zz_danger", category="zztest", risk=Risk.HIGH)
    def danger() -> str:
        """Dangerous."""
        return "did it"

    yield
    for n in ("zz_hello", "zz_shot", "zz_danger"):
        REGISTRY.unregister(n)


async def test_server_lists_and_calls(fake_tools, ctx):
    from incanta.integrations.mcp_server import build_server

    get_config().set("mcp_server.allow_categories", ["zztest"])
    async with create_connected_server_and_client_session(build_server(ctx)) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert names == {"zz_hello", "zz_shot", "zz_danger"}
        res = await client.call_tool("zz_hello", {"name": "incanta"})
        assert not res.isError and res.content[0].text == "hello incanta"
        res = await client.call_tool("zz_shot", {})
        assert res.content[1].type == "image" and res.content[1].mimeType == "image/png"
        res = await client.call_tool("zz_danger", {})
        assert res.content[0].text == "did it"
    assert ctx.asked  # HIGH risk was confirmed


async def test_server_deny_and_decline(fake_tools):
    from incanta.core.context import ToolContext
    from incanta.integrations.mcp_server import build_server

    async def no(prompt, risk):
        return False

    cfg = get_config()
    cfg.set("mcp_server.allow_categories", ["zztest"])
    cfg.set("mcp_server.deny_tools", ["zz_shot"])
    async with create_connected_server_and_client_session(build_server(ToolContext(confirm_fn=no, origin="mcp"))) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert "zz_shot" not in names
        res = await client.call_tool("zz_shot", {})
        assert res.isError
        res = await client.call_tool("zz_danger", {})
        assert res.isError and "Cancelled" in res.content[0].text


async def test_confirm_deny_mode():
    from incanta.integrations.mcp_server import mcp_confirm

    get_config().set("mcp_server.confirm", "deny")
    assert await mcp_confirm("x", 3) is False


async def test_client_proxies_fake_server(ctx):
    from incanta.integrations import mcp_client

    script = Path(__file__).with_name("fake_mcp_server.py")
    names = await mcp_client.add_server({
        "name": "fake", "command": sys.executable, "args": [str(script)],
        "tool_risk": {"echo": "safe"}, "exclude": ["boom"],
    })
    try:
        assert set(names) == {"fake__echo", "fake__add"}
        assert REGISTRY.get("fake__echo").risk == Risk.SAFE
        assert REGISTRY.get("fake__add").risk == Risk.MEDIUM
        res = await REGISTRY.call("fake__echo", {"text": "hi"}, ctx)
        assert res.ok and res.output == "echo: hi"
        res = await REGISTRY.call("fake__add", {"a": 2, "b": 3}, ctx)
        assert res.output in ("5", "5.0")
        # cached tool list lets proxies register without starting anything
        assert "fake" in mcp_client._load_cache()
    finally:
        await mcp_client.stop_all()
        for n in names:
            REGISTRY.unregister(n)


async def test_client_lazy_start_from_cache(ctx, monkeypatch):
    from incanta.integrations import mcp_client

    script = Path(__file__).with_name("fake_mcp_server.py")
    server = {"name": "lazy", "command": sys.executable, "args": [str(script)], "autostart": False}
    get_config().set("mcp.servers", [server])
    mcp_client._save_cache("lazy", [{"name": "echo", "description": "Echo", "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}}])
    status = await mcp_client.start_all()
    assert status == {"lazy": "lazy"}
    assert "lazy__echo" in REGISTRY
    try:
        res = await REGISTRY.call("lazy__echo", {"text": "yo"}, ctx)
        assert res.ok and res.output == "echo: yo"
    finally:
        await mcp_client.stop_all()
        mcp_client.MANAGER.connections.clear()
        for n in ("lazy__echo", "lazy__add", "lazy__boom"):
            REGISTRY.unregister(n)
