from __future__ import annotations

import asyncio
import io

import pytest
from PIL import Image

from capture_fakes import ScreenBackend, type_char
from incanta.core.events import EventBus
from incanta.perception import capture, screen
from incanta.perception.capture import model, service
from incanta.perception.capture.backends import BackendError
from incanta.perception.capture.gate import GateConfig
from incanta.perception.capture.ring import FrameRing, RingConfig
from incanta.perception.screen import Rect, ScreenMap


class Ctx:
    def __init__(self) -> None:
        self.bus = EventBus()


@pytest.fixture(autouse=True)
def clean_ring(monkeypatch):
    service.stop_ring()
    monkeypatch.setattr(screen, "_layout_rect", lambda: Rect(0, 0, 1920, 1080))
    yield
    service.stop_ring()


@pytest.fixture
def fake_backends(monkeypatch):
    made = []

    def make(name, interactive=False):
        if name == "broken":
            raise BackendError("nope")
        b = ScreenBackend()
        b.name = name
        made.append(b)
        return b

    monkeypatch.setattr(service, "make_backend", make)
    monkeypatch.setattr(service, "ring_config", lambda b: RingConfig(fps=20, idle_stop=0))
    return made


def test_get_ring_starts_lazily_once_and_stop(monkeypatch, fake_backends):
    monkeypatch.setattr(service, "candidates", lambda forced, ready: ["broken", "grim"])
    assert service.get_ring(None, start=False) is None
    ring = service.get_ring(Ctx())
    assert ring is not None and ring.backend.name == "grim" and ring.running
    assert service.get_ring(Ctx()) is ring and service.current_ring() is ring
    service.stop_ring()
    assert service.current_ring() is None and fake_backends[0].stopped


def test_failed_start_is_not_retried_immediately(monkeypatch, fake_backends):
    tries = []
    monkeypatch.setattr(service, "candidates", lambda forced, ready: tries.append(1) or ["broken"])
    assert service.get_ring(None) is None
    assert service.get_ring(None) is None
    assert len(tries) == 1


def test_disabled_by_config(monkeypatch, fake_backends):
    monkeypatch.setattr(service, "cfg", lambda key, default: False if key == "capture.enabled" else default)
    assert service.get_ring(None) is None


def test_portal_ready_needs_wayland_and_a_token(monkeypatch, tmp_path):
    from incanta.perception.capture.portal import TokenStore

    store = TokenStore(tmp_path / "tok")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    assert service.portal_ready(store) is False
    store.save("t")
    assert service.portal_ready(store) is True
    monkeypatch.delenv("WAYLAND_DISPLAY")
    assert service.portal_ready(store) is False


async def test_input_posted_leads_to_screen_reacted(monkeypatch):
    backend = ScreenBackend()
    ring = FrameRing(backend, GateConfig(), RingConfig(idle_stop=0))
    ctx = Ctx()
    service.set_ring(ring)
    service._wire(ring, ctx)
    events = []
    ctx.bus.subscribe(lambda ev: events.append(ev.data), {"screen_reacted"})
    backend.now = 10.0
    ring.step()
    ctx.bus.emit("input_posted", t=10.1, turn_id="turn-7")
    assert ring.last_input == pytest.approx(10.1)
    backend.now = 10.35
    backend.show(type_char(backend.screen, 700, 700))
    ring.step()
    await asyncio.sleep(0.01)
    assert len(events) == 1
    ev = events[0]
    assert ev["turn_id"] == "turn-7" and ev["latency_ms"] == 250 and ev["input_t"] == pytest.approx(10.1)


async def test_model_frame_window_crop_from_the_ring(monkeypatch):
    backend = ScreenBackend()
    ring = FrameRing(backend, GateConfig(), RingConfig(idle_stop=0))
    monkeypatch.setattr(model, "get_ring", lambda ctx, loop=None: ring)
    monkeypatch.setattr(model, "active_window_rect", lambda: Rect(81, 31, 1808, 1018))
    f = await capture.model_frame(None)
    assert f.kind == "model" and max(f.width, f.height) == 1280
    assert f.origin == (81, 31)
    # A point the model names in JPEG pixels maps back onto the window.
    assert f.to_screen(0, 0) == (81, 31)
    assert f.to_screen(f.width, f.height) == pytest.approx((81 + 1808, 31 + 1018), abs=2)
    with Image.open(io.BytesIO(f.jpeg)) as im:
        assert im.size == (f.width, f.height) and im.format == "JPEG"


def test_model_frame_clips_windows_hanging_off_screen(monkeypatch):
    monkeypatch.setattr(model, "active_window_rect", lambda: Rect(-100, 900, 600, 400))
    assert model.resolve_crop("window") == Rect(0, 900, 500, 180)
    assert model.resolve_crop("screen") is None
    assert model.resolve_crop((10, 10, 100, 50)) == Rect(10, 10, 100, 50)
    with pytest.raises(ValueError):
        model.resolve_crop("everything")


def test_model_frame_falls_back_to_screen_capture(monkeypatch):
    monkeypatch.setattr(model, "get_ring", lambda ctx, loop=None: None)
    monkeypatch.setattr(model, "active_window_rect", lambda: None)
    seen = {}

    def fake_capture(region=None, use_ring=True, **kw):
        seen["use_ring"] = use_ring
        img = Image.new("RGB", (3840, 2160))
        return img, ScreenMap(0, 0, 2.0, 2.0)

    monkeypatch.setattr(screen, "capture_mapped", fake_capture)
    f = model.model_frame_sync(None)
    assert seen["use_ring"] is False
    assert (f.width, f.height) == (1280, 720) and f.scale == pytest.approx(1280 / 1920)
    assert f.to_screen(640, 360) == (960, 540)


def test_screen_capture_prefers_a_running_ring(monkeypatch):
    backend = ScreenBackend()
    ring = FrameRing(backend, GateConfig(), RingConfig(idle_stop=0))
    monkeypatch.setattr(service, "current_ring", lambda: ring)
    monkeypatch.setattr("incanta.perception.capture.current_ring", lambda: ring)

    def no_grab(*a, **k):
        raise AssertionError("should not shell out")

    monkeypatch.setattr(screen, "_grab", no_grab)
    img, smap = screen.capture_mapped(region=(100, 100, 300, 200))
    assert img.size == (300, 200) and smap.to_logical(0, 0) == (100, 100)
    assert img.info["incanta_backend"] == "ring:fake"
    full = screen.capture()
    assert full.size == (1920, 1080)


def test_screen_capture_use_ring_false_skips_it(monkeypatch):
    ring = FrameRing(ScreenBackend(), GateConfig(), RingConfig(idle_stop=0))
    monkeypatch.setattr("incanta.perception.capture.current_ring", lambda: ring)
    monkeypatch.setattr(screen, "backend_order", lambda: ["grim"])
    monkeypatch.setattr(screen, "monitors", lambda: [Rect(0, 0, 1920, 1080, 1.0, "eDP-1", True)])
    monkeypatch.setattr(screen, "_grab", lambda b, r: (Image.new("RGB", (r.width, r.height)), True))
    img, _ = screen.capture_mapped(region=(0, 0, 10, 10), use_ring=False)
    assert img.info["incanta_backend"] == "grim"


def test_doctor_rows_are_read_only(monkeypatch):
    from incanta.perception.capture import backends, portal

    monkeypatch.setattr(backends, "session_kind", lambda: "wlroots")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    monkeypatch.setattr(portal, "find_python", lambda configured="": "/usr/bin/python3")
    monkeypatch.setattr(capture, "portal_ready", lambda: False)
    rows = capture.doctor_checks()
    assert any("--grant" in fix for ok, msg, fix in rows if not ok)
    assert all(len(r) == 3 for r in rows)


def test_doctor_check_entry():
    from incanta import doctor

    checks = doctor.check_capture()
    assert checks and all(c.group == "capture" for c in checks)
