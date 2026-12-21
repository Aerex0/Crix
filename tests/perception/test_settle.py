from __future__ import annotations

import sys
import time
import types
from dataclasses import dataclass

import pytest

from incanta.core.context import ToolContext
from incanta.perception import atspi, settle
from incanta.perception.elements import ElementTable
from incanta.perception.settle import Settle, wait_settle

from elements_fakes import WINDOW, FakeHelper


@dataclass
class Frame:
    t: float


class FakeRing:
    def __init__(self, ready=None, later=None):
        self.ready, self.later = ready, later
        self.waited = None

    def latest_change_after(self, t):
        return self.ready

    async def wait_change_after(self, t, timeout):
        self.waited = (t, timeout)
        return self.later


@pytest.fixture
def no_ring(monkeypatch):
    monkeypatch.setattr(settle, "_ring", lambda ctx: None)


@pytest.fixture
def helper(monkeypatch):
    h = FakeHelper()
    atspi.set_client(h)
    monkeypatch.setattr(atspi, "active_window", lambda: WINDOW)
    monkeypatch.setattr(atspi, "enabled", lambda: True)
    yield h
    atspi.set_client(None)


def _ctx_with_table(pid=4242):
    ctx = ToolContext()
    ctx.state["element_table"] = ElementTable([], "Compose", "mailer", time.monotonic(), pid=pid)
    return ctx


def test_describe():
    assert Settle(True, 80, "atspi", "object:children-changed").describe() == \
        "screen reacted after 80 ms (atspi, object:children-changed)"
    assert Settle(False, 1500, "frames").describe() == "nothing changed on screen within 1500 ms"
    assert "could not tell" in Settle(False, 0, "none").describe()


async def test_ring_already_has_change(monkeypatch):
    since = time.monotonic()
    ring = FakeRing(ready=Frame(since + 0.12))
    monkeypatch.setattr(settle, "_ring", lambda ctx: ring)
    res = await wait_settle(ToolContext(), since, 1.0)
    assert res == Settle(True, 120, "frames") and ring.waited is None


async def test_ring_waits_then_reports_nothing(monkeypatch):
    ring = FakeRing()
    monkeypatch.setattr(settle, "_ring", lambda ctx: ring)
    res = await wait_settle(ToolContext(), time.monotonic(), 0.5)
    assert not res.changed and res.how == "frames" and ring.waited[1] == 0.5


def test_ring_lookup_uses_capture_module(monkeypatch):
    ring = FakeRing()
    mod = types.ModuleType("incanta.perception.capture")
    mod.get_ring = lambda ctx: ring
    monkeypatch.setitem(sys.modules, "incanta.perception.capture", mod)
    assert settle._ring(ToolContext()) is ring
    mod.get_ring = lambda ctx: (_ for _ in ()).throw(RuntimeError("no portal"))
    assert settle._ring(ToolContext()) is None


async def test_atspi_events(helper, no_ring):
    since = time.monotonic()
    helper.wait_resp = {"ok": True, "changed": True, "t": since + 0.04, "kind": "object:state-changed:focused"}
    res = await wait_settle(_ctx_with_table(), since, 1.0)
    assert res == Settle(True, 40, "atspi", "object:state-changed:focused")
    cmd, args = helper.calls[-1]
    assert cmd == "wait_change" and args["pid"] == 4242 and args["since"] == since and args["timeout_ms"] == 1000


async def test_atspi_reports_nothing_changed(helper, no_ring):
    helper.wait_resp = {"ok": True, "changed": False}
    res = await wait_settle(_ctx_with_table(), time.monotonic(), 0.3)
    assert not res.changed and res.how == "atspi"


async def test_atspi_skipped_without_a_matching_table(helper, no_ring, monkeypatch):
    calls = []

    async def shot(since, timeout, thumb=None):
        calls.append(since)
        return Settle(False, 10, "screenshot")

    monkeypatch.setattr(settle, "_via_screenshot", shot)
    # No table at all, a table for another window, and a helper without events: all use pixels.
    assert (await wait_settle(ToolContext(), 1.0, 0.2)).how == "screenshot"
    assert (await wait_settle(_ctx_with_table(pid=777), 1.0, 0.2)).how == "screenshot"
    helper.wait_resp = {"ok": False, "error": "events need the GLib server"}
    assert (await wait_settle(_ctx_with_table(), 1.0, 0.2)).how == "screenshot"
    assert len(calls) == 3 and all(c == "wait_change" for c, _ in helper.calls)


async def test_screenshot_diff(monkeypatch):
    monkeypatch.setattr(settle, "_cfg", lambda k, d: 0.001 if k.endswith("poll_interval") else d)
    frames = iter([b"\x00" * 3000, b"\x00" * 3000, b"\xff" * 3000])
    since = time.monotonic()
    res = await settle._via_screenshot(since, 1.0, thumb=lambda: next(frames))
    assert res.changed and res.how == "screenshot"

    res = await settle._via_screenshot(time.monotonic(), 0.05, thumb=lambda: b"\x01" * 3000)
    assert not res.changed and res.how == "screenshot" and res.waited_ms >= 50

    res = await settle._via_screenshot(time.monotonic(), 0.05, thumb=lambda: None)
    assert res.how == "none"


def test_differs_ignores_tiny_changes():
    a = bytes(10000)
    caret = bytearray(a)
    caret[5000] = 255
    assert not settle._differs(a, bytes(caret), 0.002)
    dialog = bytearray(a)
    dialog[2000:4000] = b"\xff" * 2000
    assert settle._differs(a, bytes(dialog), 0.002)
    assert settle._differs(a, a[:-1], 0.002)
    assert not settle._differs(a, a, 0.002)


async def test_screen_reacted_is_posted_once(helper, no_ring, monkeypatch):
    """Without a ring the settle wait posts screen_reacted; with one, the ring does and settle stays quiet."""
    from incanta.core.events import EventBus

    since = time.monotonic()
    helper.wait_resp = {"ok": True, "changed": True, "t": since + 0.04, "kind": "object:children-changed"}
    ctx = _ctx_with_table()
    ctx.bus = EventBus()
    ctx.state["turn_id"] = "v7"
    seen = []
    ctx.bus.subscribe(lambda e: seen.append(e), {"screen_reacted"})
    await wait_settle(ctx, since, 1.0)
    assert len(seen) == 1 and seen[0].data["turn_id"] == "v7" and seen[0].data["how"] == "atspi"

    monkeypatch.setattr(settle, "_ring", lambda c: FakeRing(ready=Frame(since + 0.1)))
    await wait_settle(ctx, since, 1.0)
    assert len(seen) == 1
