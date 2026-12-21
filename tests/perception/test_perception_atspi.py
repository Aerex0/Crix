from __future__ import annotations

import sys
import textwrap

import pytest

from incanta.perception import atspi
from incanta.perception.atspi import Element, compute_offset

from perception_fixtures import WINDOW


def test_compute_offset_cases():
    win = atspi._Win(100, 50, 800, 600)
    assert compute_offset([0, 0, 800, 600], win) == (100, 50)          # Wayland: window-relative
    assert compute_offset([100, 50, 800, 600], win) == (0, 0)          # X11 / correct extents
    assert compute_offset([101, 51, 800, 600], win) == (0, 0)          # rounding noise
    assert compute_offset([0, 0, 0, 0], win) == (100, 50)              # zero extents
    assert compute_offset([0, 0, 800, 600], None) == (0, 0)


def test_snapshot_offsets_and_clips(fake_atspi):
    snap = atspi.snapshot_full()
    assert snap.ok and snap.app == "gedit"
    ids = [e.id for e in snap.elements]
    assert "4242/0.4.0" not in ids  # offscreen row clipped
    save = next(e for e in snap.elements if e.name == "Save")
    assert save.bbox == (800, 60, 80, 30)  # +window offset (100, 50)
    assert save.raw_bbox == (700, 10, 80, 30)
    assert save.center == (840, 75)
    req = fake_atspi.calls[-1][1]
    assert req["pid"] == 4242 and req["title"] == "notes.txt - gedit"
    assert atspi.last_snapshot() is snap


def test_snapshot_not_on_bus(fake_atspi):
    fake_atspi.snapshot = {"ok": False, "error": "application not on the accessibility bus"}
    snap = atspi.snapshot_full()
    assert not snap.ok and "does not expose an accessibility tree" in snap.error


def test_find_fuzzy(fake_atspi):
    els = atspi.snapshot()
    assert atspi.find("save button", elements=els)[0].name == "Save"
    assert atspi.find("spellcheck", elements=els)[0].name == "Spell check"
    assert atspi.find("hello world", role="field", elements=els)[0].role == "text"
    assert atspi.find("delete next to row 2", elements=els)[0].id == "4242/0.3.1.1"
    assert atspi.find("zebra crossing", elements=els) == []
    assert atspi.find("open", role="checkbox", elements=els) == []


def test_short_line(fake_atspi):
    els = atspi.snapshot()
    line = next(e for e in els if e.name == "Spell check").short()
    assert line.startswith("[4242/0.2.0] check box \"Spell check\"") and "(checked)" in line
    text = next(e for e in els if e.role == "text").short()
    assert "editable" in text and "focused" in text


def test_act_uses_atspi(fake_atspi, fake_input):
    el = atspi.find("save", elements=atspi.snapshot())[0]
    res = atspi.act(el, "click")
    assert res.ok and res.method == "action:click"
    assert fake_input.events == []


def test_act_falls_back_to_input(fake_atspi, fake_input):
    fake_atspi.act_ok = False
    els = atspi.snapshot()
    save = atspi.find("save", elements=els)[0]
    assert atspi.act(save, "click").ok
    assert fake_input.events[-1] == ("click", 840, 75, "left", 1)
    field = next(e for e in els if e.role == "text")
    assert atspi.act(field, "set_text", "hi").ok
    assert fake_input.events[-2:] == [("key", "ctrl+a"), ("type", "hi")]
    assert not atspi.act(save, "click", fallback=False).ok


def test_doctor_hint():
    assert "force-renderer-accessibility" in atspi.doctor_hint("brave-browser")
    assert "QT_LINUX" in atspi.doctor_hint("org.kde.dolphin")
    assert "OCR" in atspi.doctor_hint("foot")


FAKE_HELPER = textwrap.dedent('''
    import json, sys, time
    for line in sys.stdin:
        req = json.loads(line)
        if req["cmd"] == "hang":
            time.sleep(30)
        if req["cmd"] == "die":
            sys.exit(1)
        print(json.dumps({"id": req["id"], "ok": True, "echo": req}), flush=True)
''')


def test_helper_client_protocol(tmp_path):
    helper = tmp_path / "helper.py"
    helper.write_text(FAKE_HELPER)
    c = atspi.HelperClient(python=sys.executable, helper=helper, timeout=5)
    try:
        r = c.request("snapshot", pid=1)
        assert r["ok"] and r["echo"]["pid"] == 1
        assert c.request("ping")["ok"]
        # Hung helper: times out, is killed, and the next call restarts it.
        with pytest.raises(TimeoutError):
            c.request("hang", timeout=0.3)
        assert c.proc is None
        assert c.request("ping")["ok"]
        # Crashed helper: restarted transparently once.
        with pytest.raises(atspi.HelperError):
            c.request("die")
        assert c.request("ping")["ok"]
    finally:
        c.close()


def test_real_helper_ping_runs_under_any_python(tmp_path):
    # The helper must at least start and answer ping without gi (it reports the import error on other cmds).
    c = atspi.HelperClient(python=sys.executable, timeout=10)
    try:
        assert c.request("ping")["pong"] is True
    finally:
        c.close()
