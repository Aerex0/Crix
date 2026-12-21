"""Long-term memory tools."""

from __future__ import annotations

from incanta.core.tools import Risk, ToolContext, tool
from incanta.memory import get_store


@tool(risk=Risk.SAFE, category="memory")
async def remember(ctx: ToolContext, note: str, category: str = "general") -> str:
    """Save a durable fact about the user for future sessions (preferences, names, projects, habits).

    Args:
        note: One short fact, e.g. "Prefers lofi music while coding".
        category: preference | profile | person | project | routine | general | log.
    """
    return get_store().remember(note, category)


@tool(risk=Risk.SAFE, category="memory")
async def recall(ctx: ToolContext, query: str, limit: int = 5) -> str:
    """Search long-term memory and past session notes.

    Args:
        query: What to look for, e.g. "favourite editor" or "what did we do on monday".
        limit: Max results.
    """
    hits = await get_store().search(query, k=max(1, min(limit, 20)))
    if not hits:
        return f"Nothing in memory about '{query}'."
    out = []
    for e, _score in hits:
        when = f" ({e.date})" if e.date else ""
        out.append(f"- [{e.category}{when}] {e.text}")
    return "\n".join(out)


@tool(risk=Risk.MEDIUM, category="memory", confirm="Forget memories matching '{query}'")
async def forget(ctx: ToolContext, query: str) -> str:
    """Delete remembered facts matching a description.

    Args:
        query: Words from the fact to forget, e.g. "my old address".
    """
    removed = get_store().forget(query)
    if not removed:
        return f"I don't have anything matching '{query}'."
    return "Forgot: " + "; ".join(e.text for e in removed)
