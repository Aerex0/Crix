"""Fake LLM stream chunks for brain tests."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Literal


def text_chunks(text: str, size: int = 7) -> list[Any]:
    return [_chunk(content=text[i:i + size]) for i in range(0, len(text), size)]


def call_chunks(name: str, args: Any, idx: int = 0, call_id: str | None = None) -> list[Any]:
    raw = args if isinstance(args, str) else json.dumps(args)
    tc = SimpleNamespace(index=idx, id=call_id or f"call_{idx}", function=SimpleNamespace(name=name, arguments=raw), model_extra={})
    return [_chunk(tool_calls=[tc])]


def _chunk(content: str | None = None, tool_calls: list[Any] | None = None) -> Any:
    delta = SimpleNamespace(content=content, tool_calls=tool_calls, model_extra={})
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)])


class FakeLLM:
    """Replays scripted responses (lists of chunks); records the messages it saw."""

    def __init__(self, script: list[list[Any]], delay: float = 0.0) -> None:
        self.script = list(script)
        self.seen: list[list[dict[str, Any]]] = []
        self.delay = delay
        self.provider = "fake"
        self.model = "fake-model"
        self.settings = SimpleNamespace(provider="fake", model="fake-model")

    async def stream(self, messages, tools=None, **kw):
        import asyncio

        self.seen.append([dict(m) for m in messages])
        chunks = self.script.pop(0) if self.script else text_chunks("Done.")
        for c in chunks:
            if self.delay:
                await asyncio.sleep(self.delay)
            yield c

    async def chat(self, messages, tools=None, **kw):
        raise AssertionError("agent should stream")
