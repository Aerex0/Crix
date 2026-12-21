from __future__ import annotations

import pytest
from PIL import Image

from incanta.perception import screen
from incanta.perception.screen import Rect, ScreenMap


def test_screenmap_roundtrip_hidpi():
    m = ScreenMap(origin_x=1920, origin_y=0, scale_x=2.0, scale_y=2.0)
    assert m.to_logical(200, 100) == (2020, 50)
    assert m.to_image(2020, 50) == (200, 100)
    assert m.bbox_to_logical((0, 0, 400, 200)) == (1920, 0, 200, 100)
    assert m.bbox_to_image((1920, 0, 200, 100)) == (0, 0, 400, 200)


def test_downscale_updates_mapping():
    img = Image.new("RGB", (3136, 1764))
    img.info["incanta_map"] = ScreenMap(0, 0, 2.0, 2.0)  # HiDPI 1568x882 logical
    small, f = screen.downscale(img, 1568)
    assert small.size == (1568, 882) and f == pytest.approx(0.5)
    # One image pixel in the small image == one logical pixel now.
    assert screen.get_map(small).to_logical(100, 100) == (100, 100)


def test_to_png_bytes_is_png():
    data = screen.to_png_bytes(Image.new("RGB", (4000, 100)), max_side=1000)
    assert data[:8] == b"\x89PNG\r\n\x1a\n"


def _fake_grab_factory(full: Image.Image, cropped_by_backend: bool):
    calls = []

    def fake(backend, region):
        calls.append((backend, region))
        if cropped_by_backend and region is not None:
            s = full.width / 1920
            return full.crop((round(region.x * s), round(region.y * s), round((region.x + region.width) * s), round((region.y + region.height) * s))), True
        return full.copy(), cropped_by_backend

    return fake, calls


def test_capture_full_screen_hidpi_mapping(monkeypatch):
    full = Image.new("RGB", (3840, 2160))
    fake, _ = _fake_grab_factory(full, cropped_by_backend=False)
    monkeypatch.setattr(screen, "_grab", fake)
    monkeypatch.setattr(screen, "backend_order", lambda: ["gnome-screenshot"])
    monkeypatch.setattr(screen, "monitors", lambda: [Rect(0, 0, 1920, 1080, 2.0, "eDP-1", True)])
    img, m = screen.capture_mapped()
    assert m.scale_x == pytest.approx(2.0)
    assert m.to_logical(3840, 2160) == (1920, 1080)
    assert img.info["incanta_map"] is m


def test_capture_window_crops_for_fullscreen_backends(monkeypatch):
    full = Image.new("RGB", (3840, 2160), "black")
    full.paste((255, 0, 0), (200, 100, 1000, 700))  # window at logical 100,50 400x300
    fake, _ = _fake_grab_factory(full, cropped_by_backend=False)
    monkeypatch.setattr(screen, "_grab", fake)
    monkeypatch.setattr(screen, "backend_order", lambda: ["spectacle"])
    monkeypatch.setattr(screen, "monitors", lambda: [Rect(0, 0, 1920, 1080, 2.0, "eDP-1", True)])
    win = Rect(100, 50, 400, 300)
    img, m = screen.capture_mapped(window=win)
    assert img.size == (800, 600)
    assert img.getpixel((10, 10)) == (255, 0, 0)
    assert m.to_logical(0, 0) == (100, 50)
    assert m.to_logical(800, 600) == (500, 350)


def test_capture_region_string_and_fallback(monkeypatch):
    full = Image.new("RGB", (1920, 1080))
    fake, calls = _fake_grab_factory(full, cropped_by_backend=True)

    def flaky(backend, region):
        if backend == "grim":
            raise screen.CaptureError("grim not installed")
        return fake(backend, region)

    monkeypatch.setattr(screen, "_grab", flaky)
    monkeypatch.setattr(screen, "backend_order", lambda: ["grim", "other"])
    monkeypatch.setattr(screen, "monitors", lambda: [Rect(0, 0, 1920, 1080)])
    img, m = screen.capture_mapped(region="10,20 300x200")
    assert img.size == (300, 200)
    assert m.to_logical(0, 0) == (10, 20)
    assert img.info["incanta_backend"] == "other"


def test_capture_all_fail(monkeypatch):
    monkeypatch.setattr(screen, "backend_order", lambda: ["grim"])
    monkeypatch.setattr(screen, "_grab", lambda b, r: (_ for _ in ()).throw(screen.CaptureError("nope")))
    with pytest.raises(screen.CaptureError, match="nope"):
        screen.capture()


def test_ocr_degrades_without_tesseract(monkeypatch):
    monkeypatch.setattr(screen.shutil, "which", lambda name: None)
    ok, why = screen.ocr_available()
    assert not ok and "tesseract" in why
    assert screen.ocr(Image.new("RGB", (10, 10))) is None
    assert screen.ocr_words(Image.new("RGB", (10, 10))) is None


TSV = "\n".join([
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext",
    "5\t1\t1\t1\t1\t1\t20\t40\t60\t20\t95\tSave",
    "5\t1\t1\t1\t1\t2\t90\t40\t40\t20\t93\tAs",
    "5\t1\t2\t1\t1\t1\t400\t200\t120\t20\t91\tDownload",
    "5\t1\t2\t1\t1\t2\t530\t200\t160\t20\t90\tcomplete",
    "5\t1\t2\t1\t1\t3\t700\t200\t10\t20\t10\t~",
])


def test_parse_tsv_and_text():
    words = screen.parse_tsv(TSV, factor=2.0)
    assert [w.text for w in words] == ["Save", "As", "Download", "complete"]  # low-conf dropped
    assert words[0].bbox == (10, 20, 30, 10)  # scaled back by the upscale factor
    assert screen.words_to_text(words) == "Save As\nDownload complete"


def test_ocr_find_phrase():
    words = screen.parse_tsv(TSV)
    hits = screen.ocr_find(words, "download complete")
    assert hits and hits[0][2] == "Download complete"
    x, y, w, h = hits[0][1]
    assert (x, y) == (400, 200) and w == 290
    assert not screen.ocr_find(words, "cancel")
