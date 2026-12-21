"""Web tools: search, read pages, open links, drive a browser."""

from __future__ import annotations

import asyncio
import re
import shutil

from incanta.core.tools import Risk, ToolContext, ToolResult, tool
from incanta.integrations import web


@tool(risk=Risk.SAFE, category="web")
async def web_search(ctx: ToolContext, query: str, max_results: int = 5) -> ToolResult:
    """Search the web for current information (news, facts, prices, docs). Returns a short answer and sources.

    Args:
        query: Search query.
        max_results: Number of sources (1-10).
    """
    res = await web.search(query, max(1, min(int(max_results), 10)))
    return ToolResult(ok=True, output=res.render(), data={
        "answer": res.answer, "provider": res.provider,
        "sources": [{"title": s.title, "url": s.url, "snippet": s.snippet} for s in res.sources],
    })


@tool(risk=Risk.SAFE, category="web")
async def fetch_page(ctx: ToolContext, url: str, max_chars: int = 6000) -> str:
    """Download a web page and return its readable main text (no ads/menus).

    Args:
        url: Page URL.
        max_chars: Truncate the text to this many characters.
    """
    title, text = await web.fetch_page(url, max_chars)
    return f"# {title}\n\n{text}"


@tool(risk=Risk.LOW, category="web", confirm="Open {url}")
async def open_url(ctx: ToolContext, url: str) -> str:
    """Open a URL in the user's default browser.

    Args:
        url: The address; "example.com" is fine.
    """
    if not re.match(r"^[a-z][a-z0-9+.-]*:", url):
        url = "https://" + url
    if not url.startswith(("http://", "https://", "mailto:")):
        raise ValueError("Only http(s) and mailto links can be opened.")
    opener = shutil.which("xdg-open") or shutil.which("gio")
    if not opener:
        raise RuntimeError("xdg-open is not installed.")
    args = [opener, url] if opener.endswith("xdg-open") else [opener, "open", url]
    await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                                         start_new_session=True)
    return f"Opened {url}."


@tool(risk=Risk.MEDIUM, category="web", confirm="Let the browser agent: {task}")
async def browse_web(ctx: ToolContext, task: str) -> str:
    """Use an autonomous browser to do a multi-step web task (fill forms, compare products, log in, read inboxes).
    Slow (30s-3min); prefer web_search / fetch_page for simple lookups.

    Args:
        task: Complete instructions, e.g. "Find the cheapest return flight BLR-DEL on Dec 24 on Google Flights".
    """
    await ctx.say("Starting the browser.")
    return await web.browse(task, progress=ctx.say)


# MCP client proxies: register tools from servers in [[mcp.servers]] using the
# cached tool lists, so they are visible before start_all() and start lazily.
try:
    from incanta.integrations.mcp_client import register_cached as _register_mcp_cached

    _register_mcp_cached()
except Exception:  # noqa: BLE001
    import logging

    logging.getLogger("incanta.mcp_client").debug("mcp proxies unavailable", exc_info=True)
