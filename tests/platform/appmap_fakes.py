"""Fakes for the element, settle and safety contracts used by app map tests."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Element:
    id: int
    role: str
    name: str
    value: str | None = None
    states: frozenset[str] = frozenset()
    rect: tuple[int, int, int, int] = (0, 0, 10, 10)
    app: str = "firefox"
    path: tuple = ()


@dataclass
class ElementTable:
    elements: list[Element]
    window_title: str = "Window"
    app: str = "firefox"
    taken_at: float = 0.0

    def get(self, el_id: int) -> Element | None:
        return next((e for e in self.elements if e.id == el_id), None)

    def at(self, x: int, y: int) -> Element | None:
        inside = [e for e in self.elements
                  if e.rect[0] <= x < e.rect[0] + e.rect[2] and e.rect[1] <= y < e.rect[1] + e.rect[3]]
        return min(inside, key=lambda e: e.rect[2] * e.rect[3]) if inside else None

    def render(self, max_items: int = 80) -> str:
        return "\n".join(f'#{e.id} {e.role} "{e.name}"' for e in self.elements[:max_items])


@dataclass
class ActResult:
    ok: bool
    reason: str = ""


@dataclass
class FakeElements:
    """Stands in for ``incanta.perception.elements``: a queue of tables, a log of actions."""

    tables: list[ElementTable]
    fail: dict[int, str] = field(default_factory=dict)   # element id -> reason
    acts: list[tuple[int, str, str | None]] = field(default_factory=list)
    snapshots: int = 0

    async def snapshot(self, ctx: Any, scope: str = "focused") -> ElementTable:
        self.snapshots += 1
        return self.tables[min(self.snapshots - 1, len(self.tables) - 1)]

    async def act(self, ctx: Any, el_id: int, action: str, text: str | None = None) -> ActResult:
        self.acts.append((el_id, action, text))
        if el_id in self.fail:
            return ActResult(False, self.fail[el_id])
        return ActResult(True)


@dataclass
class FakeSettle:
    calls: list[float] = field(default_factory=list)

    async def wait_settle(self, ctx: Any, since: float, timeout: float = 2.0) -> Any:
        self.calls.append(since)
        return type("Settle", (), {"changed": True, "waited_ms": 5, "how": "fake"})()


@dataclass
class Verdict:
    decision: str
    reason: str = ""


@dataclass
class FakeGate:
    decide: Any = "allow"   # str, or callable(call, target) -> str
    seen: list[dict] = field(default_factory=list)

    def check(self, call: dict, ctx: Any, target: Any) -> Verdict:
        self.seen.append(call)
        d = self.decide(call, target) if callable(self.decide) else self.decide
        return Verdict(d, f"rule for {call['name']}")


def search_table(app: str = "firefox") -> ElementTable:
    return ElementTable([
        Element(1, "tool bar", "Navigation", rect=(0, 0, 800, 40), app=app),
        Element(2, "entry", "Search or enter address", rect=(100, 5, 500, 30), app=app),
        Element(3, "push button", "Go", rect=(610, 5, 30, 30), app=app),
        Element(4, "panel", "Results", rect=(0, 50, 800, 500), app=app),
        Element(5, "link", "Next", rect=(10, 60, 50, 20), app=app),
    ], app=app)
