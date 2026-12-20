"""Long-term memory: Markdown facts + daily notes, BM25/embedding recall.

    from incanta.memory import get_store, context_snippet, summarize_session
    prompt += context_snippet()                 # capped facts for the system prompt
    await summarize_session(messages)           # at session end (uses get_llm("fast"))
"""

from __future__ import annotations

import json
import logging
import re
from functools import lru_cache
from typing import Any

from incanta.memory.store import Entry, MemoryStore, redact

log = logging.getLogger("incanta.memory")


@lru_cache(maxsize=1)
def get_store() -> MemoryStore:
    from incanta.config import get_config

    store = MemoryStore()
    if get_config().get("memory.migrate_legacy", True):
        try:
            store.migrate_legacy()
        except Exception:  # noqa: BLE001
            log.warning("legacy memory migration failed", exc_info=True)
    return store


def context_snippet(max_chars: int | None = None, query: str | None = None) -> str:
    from incanta.config import get_config

    if not get_config().get("memory.enabled", True):
        return ""
    cap = max_chars or int(get_config().get("memory.context_chars", 1200))
    try:
        return get_store().context_snippet(cap, query=query)
    except Exception:  # noqa: BLE001
        log.warning("memory context unavailable", exc_info=True)
        return ""


SUMMARY_PROMPT = """You maintain a voice assistant's long-term memory.
Read the conversation and reply with JSON only:
{"summary": "<one or two sentences: what the user did or asked for this session>",
 "facts": ["<durable fact about the user worth remembering for months>", ...]}
Facts are stable preferences, names, projects, habits, devices ("Prefers dark mode", "Works on the Incanta repo").
Never include secrets, passwords, one-off commands or things only true today. Use [] if nothing qualifies (most sessions)."""


def _transcript(messages: list[dict[str, Any]], limit: int = 6000) -> str:
    lines = []
    for m in messages:
        role = m.get("role")
        content = m.get("content")
        if isinstance(content, list):
            content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
        if role in ("user", "assistant") and content:
            lines.append(f"{role}: {str(content).strip()}")
    text = "\n".join(lines)
    return text[-limit:]


async def summarize_session(messages: list[dict[str, Any]], llm: Any = None) -> str:
    """Summarise a finished session into the daily note and save durable facts."""
    text = _transcript(messages)
    if len([m for m in messages if m.get("role") == "user"]) < 2 or len(text) < 80:
        return "Session too short to summarise."
    if llm is None:
        from incanta.brain.llm import get_llm

        llm = get_llm("fast")
    raw = await llm.complete(text, system=SUMMARY_PROMPT, temperature=0.1)
    m = re.search(r"\{.*\}", raw, re.S)
    try:
        data = json.loads(m.group(0) if m else raw)
    except Exception:  # noqa: BLE001
        data = {"summary": raw.strip()[:300], "facts": []}
    store = get_store()
    summary = str(data.get("summary", "")).strip()
    if summary:
        store.log(summary, "session")
    saved = 0
    for fact in list(data.get("facts") or [])[:5]:
        if isinstance(fact, str) and fact.strip():
            if store.remember(fact, "general").startswith("Remembered"):
                saved += 1
    return f"Session summarised; {saved} new fact(s)."


__all__ = ["MemoryStore", "Entry", "redact", "get_store", "context_snippet", "summarize_session"]
