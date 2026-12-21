from __future__ import annotations

import io
import json
import os
import stat
import sys
import textwrap

import numpy as np
import pytest
from PIL import Image

from incanta.perception.capture import backends, portal
from incanta.perception.capture import portal_helper as helper
from incanta.perception.capture.backends import BackendError, GrimBackend, X11Backend, candidates, crop_grab
from incanta.perception.capture.frame import Grab
from incanta.perception.capture.portal import PortalBackend, TokenStore, read_message
from incanta.perception.screen import Rect, ScreenMap


def ppm_bytes(img: Image.Image) -> bytes:
    return f"P6\n{img.width} {img.height}\n255\n".encode() + img.tobytes()


# -- grim ------------------------------------------------------------------------


def test_grim_ticks_with_uncompressed_ppm_and_reuses_the_tick_for_a_change_grab():
    calls = []
    screen = Image.new("RGB", (1920, 1080), (200, 200, 200))

    def run(cmd, timeout):
        calls.append(cmd)
        if "-g" in cmd:
            return ppm_bytes(Image.new("RGB", (400, 300), (1, 2, 3)))
        return ppm_bytes(screen)

    b = GrimBackend(thumb_width=320, run=run, layout=lambda: Rect(0, 0, 1920, 1080))
    b.start()
    th = b.thumb()
    assert th.grey.shape == (180, 320) and th.seq == 1
    assert calls[0] == ["grim", "-t", "ppm", "-s", "1", "-"]
    g = b.grab()
    assert len(calls) == 1 and g.image.size == (1920, 1080) and g.seq == 1   # no second capture
    r = b.grab(Rect(10, 20, 400, 300))
    assert calls[-1][-3:] == ["-g", "10,20 400x300", "-"]
    assert r.smap.to_logical(0, 0) == (10, 20) and r.smap.scale_x == 1.0
    b.grab(fresh=True)
    assert len(calls) == 3


def test_grim_hidpi_mapping_when_not_logical():
    b = GrimBackend(logical=False, run=lambda c, t: ppm_bytes(Image.new("RGB", (3840, 2160))),
                    layout=lambda: Rect(0, 0, 1920, 1080))
    b.start()
    b.thumb()
    g = b.grab()
    assert g.smap.scale_x == 2.0 and g.smap.to_logical(200, 100) == (100, 50)
    assert "-s" not in b._cmd()


def test_grim_missing_binary(monkeypatch):
    monkeypatch.setattr(backends.shutil, "which", lambda name: None)
    with pytest.raises(BackendError):
        GrimBackend().start()


def test_x11_backend_with_injected_grab():
    img = Image.new("RGB", (800, 600), (9, 9, 9))
    b = X11Backend(thumb_width=200, grab_fn=lambda: img)
    b.start()
    assert b.layout.width == 800
    assert b.thumb().grey.shape == (150, 200)
    part = b.grab(Rect(100, 100, 50, 40))
    assert part.image.size == (50, 40) and part.smap.to_logical(0, 0) == (100, 100)


def test_crop_grab_hidpi_and_outside():
    g = Grab(Image.new("RGB", (400, 200)), ScreenMap(100, 0, 2.0, 2.0), 1.0)
    c = crop_grab(g, Rect(150, 20, 50, 30))
    assert c.image.size == (100, 60) and c.smap.to_logical(0, 0) == (150, 20)
    with pytest.raises(BackendError):
        crop_grab(g, Rect(0, 500, 10, 10))


def test_candidates(monkeypatch):
    monkeypatch.setattr(backends, "session_kind", lambda: "wlroots")
    assert candidates("auto", portal_ready=True) == ["portal", "grim"]
    assert candidates("auto", portal_ready=False) == ["grim"]
    assert candidates("x11") == ["x11"]
    monkeypatch.setattr(backends, "session_kind", lambda: "gnome")
    assert candidates("auto", False) == []
    monkeypatch.setattr(backends, "session_kind", lambda: "x11")
    assert candidates("auto", False) == ["x11", "grim"]


# -- portal helper (pure parts, run under the venv) ------------------------------


def test_request_path():
    assert helper.request_path(":1.42", "tok") == "/org/freedesktop/portal/desktop/request/1_42/tok"


def test_select_options_persist_and_restore():
    o = helper.select_options("t1", "restore-me", helper.pick_cursor_mode(3), version=6)
    assert o["types"] == ("u", 1) and o["multiple"] == ("b", False)
    assert o["cursor_mode"] == ("u", 1)                 # hidden: pointer motion is not a change
    assert o["persist_mode"] == ("u", 2) and o["restore_token"] == ("s", "restore-me")
    old = helper.select_options("t1", "restore-me", 0, version=3)
    assert "persist_mode" not in old and "restore_token" not in old and "cursor_mode" not in old
    assert helper.pick_cursor_mode(2) == 2 and helper.pick_cursor_mode(0) == 0


def test_parse_streams():
    s = helper.parse_streams([(57, {"position": (1920, 0), "size": (2560, 1440), "source_type": 1,
                                    "pipewire-serial": 900}), ("bad",)])
    assert s == [{"node": 57, "position": [1920, 0], "size": [2560, 1440], "source_type": 1, "serial": 900}]


def test_pipeline_prefers_the_serial():
    assert "target-object=900" in helper.pipeline_description(7, {"node": 57, "serial": 900})
    d = helper.pipeline_description(7, {"node": 57})
    assert "path=57" in d and "fd=7" in d and "DMABuf" not in d and "appsink name=sink" in d


def test_helper_thumb_bytes_matches_frame_thumb():
    w, h = 1920, 1080
    arr = np.zeros((h, w, 4), np.uint8)
    arr[..., 2] = 255                                       # BGRx red
    data, tw, th = helper.thumb_bytes(arr.tobytes(), w, h, w * 4, "BGRx", 320)
    assert (tw, th) == (320, 180) and len(data) == tw * th
    assert set(data) == {(255 * 77) >> 8}


def test_helper_writer_frames_payloads():
    buf = io.BytesIO()
    helper.Out(buf).send({"type": "thumb", "w": 2, "h": 1}, b"\x01\x02")
    buf.seek(0)
    header, payload = read_message(buf)
    assert header["len"] == 2 and payload == b"\x01\x02"
    assert read_message(buf) is None


# -- portal backend against a fake helper -------------------------------------------

FAKE_HELPER = textwrap.dedent("""
    import json, os, sys
    out = sys.stdout.buffer
    def send(h, p=None):
        if p is not None:
            h = dict(h, len=len(p))
        out.write((json.dumps(h) + "\\n").encode())
        if p is not None:
            out.write(p)
        out.flush()
    tok = os.environ.get("INCANTA_PORTAL_TOKEN")
    if MODE == "deny":
        send({"type": "error", "code": "needs_grant", "message": "not granted"})
        sys.exit(3)
    send({"type": "ready", "streams": [{"node": 5, "position": [1920, 0], "size": [20, 10]}],
          "restore_token": "next-" + str(tok)})
    send({"type": "thumb", "seq": 1, "t": 12.5, "w": 4, "h": 2}, bytes(range(8)))
    for line in sys.stdin:
        cmd = json.loads(line)["cmd"]
        if cmd == "grab":
            px = bytes([0, 0, 255, 0]) * 40 * 20       # BGRx red, 40x20 = 2x HiDPI of 20x10
            send({"type": "frame", "seq": 1, "t": 12.5, "width": 40, "height": 20, "stride": 160,
                  "format": "BGRx"}, px)
        elif cmd == "stop":
            break
""")


def fake_backend(tmp_path, mode="ok", token="first"):
    script = tmp_path / "fake_helper.py"
    script.write_text(f"MODE = {mode!r}\n" + FAKE_HELPER)
    store = TokenStore(tmp_path / "state" / "portal-token")
    if token:
        store.save(token)
    return PortalBackend(command=[sys.executable, str(script)], tokens=store, ready_timeout=10), store


def test_portal_backend_streams_thumbs_grabs_and_rotates_the_token(tmp_path):
    b, store = fake_backend(tmp_path)
    b.start()
    try:
        assert store.load() == "next-first"                      # single-use token replaced
        assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600
        assert b.layout == Rect(1920, 0, 20, 10)
        for _ in range(100):
            th = b.thumb()
            if th is not None:
                break
            import time
            time.sleep(0.02)
        assert th is not None and th.grey.shape == (2, 4) and th.t == 12.5
        assert b.thumb() is None                                  # consumed: no new damage
        g = b.grab()
        assert g.image.size == (40, 20) and g.image.getpixel((0, 0)) == (255, 0, 0)
        assert g.smap.scale_x == 2.0 and g.smap.to_logical(0, 0) == (1920, 0)
        part = b.grab(Rect(1925, 2, 10, 5))
        assert part.image.size == (20, 10)
        assert b.covers(Rect(1925, 2, 10, 5)) and not b.covers(Rect(0, 0, 10, 10))
        assert b.child_pids()
    finally:
        b.stop()
    assert not b.alive


def test_portal_backend_refuses_without_a_grant(tmp_path):
    b, _ = fake_backend(tmp_path, token=None)
    with pytest.raises(BackendError, match="incanta capture --grant"):
        b.start()
    assert b.proc is None                                         # nothing spawned, no dialog


def test_portal_backend_needs_grant_clears_a_dead_token(tmp_path):
    b, store = fake_backend(tmp_path, mode="deny")
    with pytest.raises(BackendError, match="needs_grant"):
        b.start()
    assert store.load() is None


def test_token_store_roundtrip(tmp_path):
    s = TokenStore(tmp_path / "x" / "tok")
    assert s.load() is None
    s.save(None)
    assert s.load() is None
    s.save("abc")
    assert s.load() == "abc"
    s.clear()
    assert s.load() is None


def test_find_python_is_cached(monkeypatch):
    calls = []
    monkeypatch.setattr(portal, "_PYTHON_CACHE", {})

    def fake_run(cmd, **kw):
        calls.append(cmd[0])

        class R:
            returncode = 1
        return R()

    monkeypatch.setattr(portal.subprocess, "run", fake_run)
    assert portal.find_python("/nonexistent/python") is None
    n = len(calls)
    assert portal.find_python("/nonexistent/python") is None and len(calls) == n


def test_helper_serve_without_token_reports_needs_grant(monkeypatch, capsysbinary):
    monkeypatch.delenv("INCANTA_PORTAL_TOKEN", raising=False)
    assert helper.serve([]) == 3
    header = json.loads(capsysbinary.readouterr().out.splitlines()[0])
    assert header["code"] == "needs_grant"


def test_dialog_wait_gives_a_person_time_to_pick_only_when_interactive():
    assert helper.dialog_wait(True, 4.0) == 120.0
    assert helper.dialog_wait(False, 4.0) == 4.0


class _SlowStartBackend:
    def __init__(self, fails: int) -> None:
        self.fails = fails

    def grab(self) -> str:
        if self.fails:
            self.fails -= 1
            raise BackendError("no frame yet")
        return "frame"


def test_first_grab_waits_for_the_first_frame():
    from incanta.perception.capture.cli import first_grab

    assert first_grab(_SlowStartBackend(fails=3), wait_s=1.0, poll_s=0.0) == "frame"


def test_first_grab_gives_up_after_the_wait():
    from incanta.perception.capture.cli import first_grab

    with pytest.raises(BackendError, match="no frame yet"):
        first_grab(_SlowStartBackend(fails=10**6), wait_s=0.05, poll_s=0.01)
