"""Small stand-ins for element tables and line commands, shaped like the real contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from incanta.core.context import ToolContext
from incanta.core.events import EventBus


@dataclass(frozen=True)
class El:
    id: int
    role: str
    name: str
    value: str | None = None
    states: frozenset = frozenset()
    rect: tuple = (0, 0, 10, 10)
    app: str = "firefox"
    path: tuple = ()


@dataclass
class Table:
    elements: list
    window_title: str = ""
    app: str = "firefox"
    taken_at: float = 0.0

    def get(self, i: int) -> El | None:
        return next((e for e in self.elements if e.id == i), None)

    def at(self, x: int, y: int) -> El | None:
        hits = [e for e in self.elements
                if e.rect[0] <= x < e.rect[0] + e.rect[2] and e.rect[1] <= y < e.rect[1] + e.rect[3]]
        return min(hits, key=lambda e: e.rect[2] * e.rect[3]) if hits else None


@dataclass
class Cmd:
    verb: str
    args: Any = field(default_factory=dict)
    raw: str = ""


@pytest.fixture(autouse=True)
def _no_compositor(monkeypatch):
    from incanta.safety import gate

    monkeypatch.setattr(gate, "compositor_binds", lambda desktop: set())


@pytest.fixture
def make_ctx():
    def make(mode: str = "normal", desktop: str = "hyprland", **state: Any) -> ToolContext:
        ctx = ToolContext(mode=mode, bus=EventBus(), origin="test")
        ctx.state.update({"desktop": desktop, **state})
        return ctx

    return make
