from __future__ import annotations

import os

from incanta.input import evdev
from incanta.input.takeover import CursorPoller, InjectionLedger, TakeoverDetector, UserEvent

PROC = """I: Bus=0011 Vendor=0001 Product=0001 Version=ab41
N: Name="AT Translated Set 2 keyboard"
H: Handlers=sysrq kbd leds event3
B: EV=120013
B: KEY=402000000 3803078f800d001 feffffdfffefffff fffffffffffffffe

I: Bus=0003 Vendor=25a7 Product=fa61 Version=0110
N: Name="2.4G Mouse"
H: Handlers=mouse0 event6
B: EV=17
B: KEY=1f0000 0 0 0 0
B: REL=1943

I: Bus=0006 Vendor=0000 Product=0000 Version=0000
N: Name="ydotoold virtual device"
H: Handlers=sysrq kbd mouse2 event27
B: EV=7
B: KEY=1f0000 0 0 0 0 0 0 0 3803078f800d001 feffffdfffefffff fffffffffffffffe
B: REL=143

I: Bus=0019 Vendor=0000 Product=0001 Version=0000
N: Name="Power Button"
H: Handlers=kbd event1
B: EV=3
B: KEY=10000000000000 0
"""


def test_parse_devices_classifies():
    devs = {d.name: d for d in evdev.parse_devices(PROC)}
    assert devs["AT Translated Set 2 keyboard"].keyboard
    assert devs["2.4G Mouse"].pointer and not devs["2.4G Mouse"].keyboard
    assert devs["ydotoold virtual device"].virtual
    assert "Power Button" not in devs  # no Escape key, no pointer
    assert devs["2.4G Mouse"].path.name == "event6"


def test_readable_skips_virtual_and_unreadable(monkeypatch):
    devs = evdev.parse_devices(PROC)
    monkeypatch.setattr(os, "access", lambda p, mode: True)
    names = [d.name for d in evdev.readable_devices(devs)]
    assert "ydotoold virtual device" not in names and len(names) == 2
    monkeypatch.setattr(os, "access", lambda p, mode: False)
    assert evdev.readable_devices(devs) == []


def test_translate():
    t = 5.0
    assert evdev.translate(evdev.EV_KEY, evdev.KEY_ESC, 1, t).kind == "esc"
    assert evdev.translate(evdev.EV_KEY, evdev.KEY_ESC, 0, t) is None  # release
    assert evdev.translate(evdev.EV_KEY, 30, 2, t) is None  # autorepeat
    assert evdev.translate(evdev.EV_KEY, 30, 1, t).kind == "key"
    assert evdev.translate(evdev.EV_KEY, 0x110, 1, t).kind == "button"
    assert evdev.translate(evdev.EV_REL, evdev.REL_WHEEL, -1, t).kind == "scroll"
    m = evdev.translate(evdev.EV_REL, evdev.REL_X, -7, t)
    assert m.kind == "motion" and m.distance == 7


def test_listener_reads_raw_events(tmp_path):
    r, w = os.pipe()
    seen = []
    dev = evdev.InputDevice("kbd", tmp_path / "x", keyboard=True)
    listener = evdev.EvdevListener([dev], seen.append)
    listener._fds[r] = dev
    os.write(w, evdev.EVENT.pack(0, 0, evdev.EV_KEY, evdev.KEY_ESC, 1) + evdev.EVENT.pack(0, 0, 0, 0, 0))
    listener._drain(r)
    os.close(r)
    os.close(w)
    assert [e.kind for e in seen] == ["esc"]


def test_detector_keys_pause_motion_needs_more():
    d = TakeoverDetector()
    assert d.observe(UserEvent("key", 1.0), busy=True) == "pause"
    assert d.observe(UserEvent("key", 1.0), busy=False) == "ignore"
    assert d.observe(UserEvent("esc", 1.0), busy=False) == "esc"
    assert d.observe(UserEvent("motion", 2.0, distance=2), busy=True) == "ignore"
    assert d.observe(UserEvent("motion", 2.1, distance=2), busy=True) == "ignore"
    assert d.observe(UserEvent("motion", 2.2, distance=2), busy=True) == "pause"
    # Spread-out jitter never adds up.
    assert d.observe(UserEvent("motion", 5.0, distance=2), busy=True) == "ignore"
    assert d.observe(UserEvent("motion", 5.5, distance=2), busy=True) == "ignore"
    # One big shove is enough.
    assert d.observe(UserEvent("motion", 9.0, distance=40), busy=True) == "pause"


def test_detector_ignores_injected_and_ledger_windows():
    ledger = InjectionLedger(grace=0.1)
    d = TakeoverDetector(ledger)
    assert d.observe(UserEvent("button", 1.0, injected=True), busy=True) == "ignore"
    ledger.begin((10, 10))
    assert d.observe(UserEvent("button", 1.0), busy=True) == "ignore"
    ledger.end(now=1.0)
    assert d.observe(UserEvent("button", 1.05), busy=True) == "ignore"
    assert d.observe(UserEvent("button", 1.5), busy=True) == "pause"


def test_cursor_poller_reports_user_moves_only():
    pos = [(0, 0)]
    seen = []
    ledger = InjectionLedger(grace=0.0)
    p = CursorPoller(lambda: pos[0], seen.append, ledger)
    assert p.poll_once(now=1.0) is None  # first sample is the baseline
    pos[0] = (30, 40)
    ev = p.poll_once(now=2.0)
    assert ev.kind == "motion" and ev.distance == 50 and not ev.injected
    ledger.begin((100, 100))
    ledger.end(now=0.0)
    pos[0] = (100, 101)  # where we put it (within tolerance)
    assert p.poll_once(now=3.0).injected
    assert p.poll_once(now=4.0) is None  # unchanged


def test_cursor_poller_survives_read_errors():
    def boom():
        raise OSError("socket gone")

    assert CursorPoller(boom, lambda e: None).poll_once() is None
