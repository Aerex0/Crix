from __future__ import annotations

import asyncio

from incanta.core.events import EventBus
from incanta.core.killswitch import DoubleTap, KillSwitch, blocked_reason, use_killswitch
from incanta.input.takeover import LEDGER, TakeoverDetector, UserEvent


class Keys:
    def __init__(self, name="fake", ok=True):
        self.name = name
        self.ok = ok
        self.signal = None
        self.disarmed = 0

    def arm(self, on_signal):
        if not self.ok:
            raise RuntimeError(f"{self.name} unavailable")
        self.signal = on_signal
        return f"Esc twice ({self.name})"

    def disarm(self):
        self.disarmed += 1


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def make(*backends, clock=None):
    bus = EventBus()
    events = []
    bus.subscribe(lambda e: events.append(e))
    sw = KillSwitch(list(backends), bus=bus, clock=clock or Clock())
    sw.events = events  # type: ignore[attr-defined]
    use_killswitch(sw)
    return sw


def test_double_tap_window():
    tap = DoubleTap(1.0)
    assert not tap.press(0.0)
    assert tap.press(0.9)
    assert not tap.press(1.0)  # the pair was consumed
    assert not tap.press(2.5)  # too late after the previous single press
    assert tap.press(3.0)


def test_first_working_backend_wins():
    bad, good = Keys("hyprland", ok=False), Keys("portal")
    sw = make(bad, good)
    assert sw.arm()
    assert sw.armed_by == "portal" and sw.status() == (True, "Esc twice (portal)")


def test_no_backend_reports_why():
    sw = make(Keys("a", ok=False), Keys("b", ok=False))
    assert not sw.arm()
    bound, why = sw.status()
    assert not bound and "a unavailable" in why and "b unavailable" in why


def test_esc_twice_stops_everything():
    clock = Clock()
    keys = Keys()
    sw = make(keys, clock=clock)
    sw.arm()
    stops = []
    sw.add_handler(lambda kind, reason: stops.append((kind, reason)))
    released = []
    sw.add_releaser(lambda: released.append(True))
    keys.signal("esc")
    assert not sw.stopped
    clock.t += 0.4
    keys.signal("esc")
    assert sw.stopped and stops == [("kill", "Esc pressed twice")] and released == [True]
    kinds = [e.kind for e in sw.events]
    assert "kill_switch" in kinds and "companion" in kinds
    assert "stopped by the user" in blocked_reason()


def test_slow_escapes_do_nothing():
    clock = Clock()
    keys = Keys()
    sw = make(keys, clock=clock)
    sw.arm()
    keys.signal("esc")
    clock.t += 1.5
    keys.signal("esc")
    assert not sw.stopped


def test_stop_chord_is_immediate_and_lost_backend_stops():
    keys = Keys()
    sw = make(keys)
    sw.arm()
    keys.signal("stop")
    assert sw.stopped
    sw.reset()
    keys.signal("lost")
    assert sw.stopped and not sw.armed


def test_our_own_escape_is_ignored():
    clock = Clock()
    keys = Keys()
    sw = make(keys, clock=clock)
    sw.arm()
    LEDGER.begin_escape()
    try:
        keys.signal("esc")
        keys.signal("esc")
    finally:
        LEDGER.end_escape(now=-1e9)  # make the grace window already over
    assert not sw.stopped


def test_confirmations_are_cancelled():
    from incanta.core.confirm import BROKER

    async def run():
        sw = make(Keys())
        waiter = asyncio.ensure_future(BROKER.wait("send it?", 2, timeout=5))
        await asyncio.sleep(0)
        sw.trigger("test")
        return await waiter

    assert asyncio.run(run()) is False


def test_async_handler_runs_on_the_loop():
    async def run():
        sw = make(Keys())
        hits = []

        async def handler(kind, reason):
            hits.append(kind)

        sw.add_handler(handler)
        sw.trigger("x")
        await asyncio.sleep(0)
        return hits

    assert asyncio.run(run()) == ["kill"]


def test_takeover_pauses_and_next_command_resumes():
    sw = make(Keys())
    det = TakeoverDetector()
    sw.on_user_event(UserEvent("key", 1.0), True, det)
    assert sw.paused and "took over" in sw.blocked_reason()
    assert [e.kind for e in sw.events][0] == "takeover"
    sw.bus.emit("state", state="thinking")  # still the old turn winding down
    assert sw.paused
    sw.bus.emit("state", state="idle")
    sw.bus.emit("state", state="listening")
    assert not sw.paused and sw.blocked_reason() == ""


def test_kill_resets_on_final_transcript_after_idle():
    sw = make(Keys())
    sw.trigger("x")
    sw.bus.emit("transcript", text="hi", final=True)
    assert sw.stopped
    sw.bus.emit("state", state="idle")
    sw.bus.emit("transcript", text="open firefox", final=True)
    assert not sw.stopped


def test_takeover_ignored_when_not_busy():
    sw = make(Keys())
    sw.on_user_event(UserEvent("key", 1.0), False, TakeoverDetector())
    assert not sw.paused


def test_disarm_calls_backend():
    keys = Keys()
    sw = make(keys)
    sw.arm()
    sw.disarm()
    assert keys.disarmed == 1 and not sw.armed


def _fake_start(calls):
    class Switch:
        def status(self):
            return False, "test"

        def disarm(self):
            calls.append("disarm")

    def start(bus=None, on_stop=None):
        calls.append(("start", bus, on_stop))
        return Switch()

    return start


def test_chat_session_arms_the_kill_switch(monkeypatch):
    from types import SimpleNamespace

    from incanta import cli
    from incanta.core import killswitch
    from incanta.core.events import EventBus

    from incanta.core import clock

    calls = []
    monkeypatch.setattr(killswitch, "start", _fake_start(calls))
    monkeypatch.setattr(clock, "install", lambda bus=None, **kw: calls.append("clock"))
    agent = SimpleNamespace(ctx=SimpleNamespace(bus=EventBus()), interrupt=lambda: None)
    sw = cli._start_session(agent)
    assert calls[0] == "clock"
    assert calls[1][0] == "start" and calls[1][1] is agent.ctx.bus and calls[1][2] is agent.interrupt
    sw.disarm()
    assert calls[-1] == "disarm"


def test_voice_runtime_arms_the_kill_switch(monkeypatch):
    from types import SimpleNamespace

    from incanta.core import killswitch
    from incanta.voice import runtime

    calls = []
    monkeypatch.setattr(killswitch, "start", _fake_start(calls))
    rt = SimpleNamespace(bus=object(), interrupt=lambda: None)
    assert runtime._start_killswitch(rt) is not None
    assert calls[0][1] is rt.bus and calls[0][2] is rt.interrupt
