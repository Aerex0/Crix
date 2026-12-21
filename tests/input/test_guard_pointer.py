from __future__ import annotations

import math

import pytest

from incanta.core.events import EventBus
from incanta.core.killswitch import KillSwitch, use_killswitch
from incanta.input.base import InputBackend
from incanta.input.guard import GuardedInput, TakeoverWatch
from incanta.input.keys import InputError
from incanta.input.pointer import GlideSettings, choose_warp, ease_in_out_cubic, glide, glide_path
from incanta.input.takeover import InjectionLedger


class Recorder(InputBackend):
    name = "rec"

    def __init__(self):
        self.calls = []

    @classmethod
    def available(cls):
        return True

    def type_text(self, text):
        self.calls.append(("type", text))

    def key(self, combo):
        self.calls.append(("key", combo))

    def move(self, x, y):
        self.calls.append(("move", x, y))

    def click(self, x=None, y=None, button="left", count=1):
        self.calls.append(("click", x, y, button, count))

    def scroll(self, direction, amount=3):
        self.calls.append(("scroll", direction, amount))

    def drag(self, x1, y1, x2, y2):
        self.calls.append(("drag", x1, y1, x2, y2))

    def mouse_down(self, button="left"):
        self.calls.append(("down", button))

    def mouse_up(self, button="left"):
        self.calls.append(("up", button))


class NoWatch(TakeoverWatch):
    def __init__(self):
        super().__init__(InjectionLedger())
        self.engaged = 0

    def engage(self):
        self.engaged += 1


@pytest.fixture
def switch():
    sw = KillSwitch([], bus=EventBus())
    use_killswitch(sw)
    return sw


def make(switch, **kw):
    inner = Recorder()
    events = []
    warps = []
    sleeps = []
    kw.setdefault("warp", lambda x, y: warps.append((x, y)))
    g = GuardedInput(inner, switch=lambda: switch, emit=lambda kind, **d: events.append((kind, d)),
                     sleep=sleeps.append, watch=NoWatch(), ledger=InjectionLedger(), **kw)
    return g, inner, events, warps, sleeps


# -- pointer paths ---------------------------------------------------------------


def test_easing_endpoints():
    assert ease_in_out_cubic(0) == 0 and ease_in_out_cubic(1) == 1
    assert ease_in_out_cubic(0.25) < 0.25 < 0.75 < ease_in_out_cubic(0.75)


def test_glide_path_shape():
    pts = glide_path(0, 0, 600, 0, GlideSettings(steps=12, duration_ms=200, curve=0.1))
    assert 10 <= len(pts) <= 12
    assert pts[-1] == (600, 0)
    xs = [p[0] for p in pts]
    assert xs == sorted(xs)  # never goes backwards
    assert max(abs(p[1]) for p in pts) > 5  # bowed, not a ruler line
    steps = [math.dist(a, b) for a, b in zip([(0, 0)] + pts, pts)]
    assert steps[0] < steps[len(steps) // 2]  # eased: slow start, fast middle


def test_glide_short_hop_is_one_step():
    assert glide_path(10, 10, 13, 12) == [(13, 12)]


def test_glide_runs_in_about_the_configured_time():
    warps, sleeps = [], []
    n = glide(lambda x, y: warps.append((x, y)), (0, 0), (500, 300), GlideSettings(12, 200), sleep=sleeps.append)
    assert n == len(warps) and warps[-1] == (500, 300)
    assert 0.15 <= sum(sleeps) <= 0.2


def test_glide_stops_when_told():
    warps = []
    calls = iter([False, False, True])
    n = glide(lambda x, y: warps.append((x, y)), (0, 0), (500, 0), GlideSettings(12, 200), sleep=lambda s: None,
              should_stop=lambda: next(calls, True))
    assert n == 2 and len(warps) == 2


def test_choose_warp_without_desktop():
    assert choose_warp("auto") == ("backend", None)


def test_choose_warp_prefers_desktop(monkeypatch):
    from incanta.input import pointer

    monkeypatch.setattr(pointer, "desktop_warp", lambda: (lambda x, y: None, None))
    name, warp = choose_warp("auto")
    assert name == "desktop" and warp is not None


# -- guard -------------------------------------------------------------------------


def test_click_flies_companion_then_teleports(switch):
    g, inner, events, warps, sleeps = make(switch, motion="teleport", lead_ms=90)
    g.click(400, 300)
    assert warps == [(400, 300)]
    assert inner.calls == [("click", None, None, "left", 1)]
    kinds = [k for k, _ in events]
    assert kinds == ["companion_move", "input_posted"]
    assert events[0][1]["x"] == 400 and events[0][1]["action"] == "click"
    assert sleeps == [0.09]
    assert events[1][1]["op"] == "click" and "t" in events[1][1]


def test_click_glides_when_configured(switch):
    g, inner, events, warps, sleeps = make(switch, motion="glide", lead_ms=0, read_pos=lambda: (0, 0),
                                           glide=GlideSettings(12, 200))
    g.click(800, 400)
    assert len(warps) >= 10 and warps[-1] == (800, 400)
    assert inner.calls[-1][0] == "click"


def test_without_warp_uses_backend_move(switch):
    g, inner, *_ = make(switch, warp=None, lead_ms=0)
    g.move(5, 6)
    assert inner.calls == [("move", 5, 6)]
    assert g.pos == (5, 6)


def test_refuses_after_kill_and_releases_buttons(switch):
    g, inner, *_ = make(switch, lead_ms=0)
    g.mouse_down("left")
    switch.trigger("Esc pressed twice")
    assert ("up", "left") in inner.calls and not g.held
    with pytest.raises(InputError, match="stopped"):
        g.type_text("hello")
    with pytest.raises(InputError):
        g.click(1, 1)
    switch.reset()
    g.type_text("hello")
    assert inner.calls[-1] == ("type", "hello")


def test_kill_mid_glide_skips_the_click(switch):
    calls = {"n": 0}

    def warp(x, y):
        calls["n"] += 1
        if calls["n"] == 3:
            switch.trigger("Esc pressed twice")

    g, inner, *_ = make(switch, warp=warp, motion="glide", lead_ms=0, read_pos=lambda: (0, 0))
    with pytest.raises(InputError):
        g.click(900, 500)
    assert not any(c[0] == "click" for c in inner.calls)
    assert calls["n"] == 3


def test_takeover_pauses_posting(switch):
    g, inner, *_ = make(switch, lead_ms=0)
    switch.takeover("user motion")
    with pytest.raises(InputError, match="took over"):
        g.key("ctrl+c")


def test_injected_escape_is_marked(switch):
    ledger = InjectionLedger(grace=10)
    g = GuardedInput(Recorder(), switch=lambda: switch, emit=lambda *a, **k: None, watch=NoWatch(), ledger=ledger,
                     lead_ms=0)
    assert not ledger.injected_escape()
    g.key("Escape")
    assert ledger.injected_escape()


def test_ledger_marks_posting_window(switch):
    ledger = InjectionLedger(grace=0.0)
    seen = []

    class Spy(Recorder):
        def type_text(self, text):
            seen.append(ledger.busy())

    g = GuardedInput(Spy(), switch=lambda: switch, emit=lambda *a, **k: None, watch=NoWatch(), ledger=ledger)
    g.type_text("x")
    assert seen == [True]


def test_watch_engaged_per_op(switch):
    g, *_ = make(switch, lead_ms=0)
    g.key("a")
    g.scroll("down")
    assert g.watch.engaged == 2


def test_passthrough_attributes(switch):
    g, inner, *_ = make(switch)
    inner.paste = "hook"
    assert g.paste == "hook" and g.name == "rec"


def test_get_input_is_guarded(monkeypatch):
    from incanta import input as inp

    monkeypatch.setenv("INCANTA__INPUT__BACKEND", "ydotool")
    from incanta import config

    config.reset_config()
    inp.reset_input()
    backend = inp.get_input()
    assert isinstance(backend, GuardedInput) and backend.name == "ydotool"
    monkeypatch.setenv("INCANTA__INPUT__GUARD", "false")
    config.reset_config()
    inp.reset_input()
    assert not isinstance(inp.get_input(), GuardedInput)


def test_watch_starts_poller_and_stops_on_idle(switch):
    from incanta.core import events as ev_mod

    pos = [(0, 0)]
    watch = TakeoverWatch(InjectionLedger(), lambda: switch, read_pos=lambda: pos[0])
    watch.engage()
    try:
        assert watch.busy and watch._poller is not None and watch._poller.running
    finally:
        ev_mod.BUS.emit("state", state="idle")
    assert not watch.busy
    watch._poller._thread.join(1)
    assert not watch._poller.running
