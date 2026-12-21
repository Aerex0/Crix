from __future__ import annotations

import io

import numpy as np
import pytest
from PIL import Image

from capture_fakes import H, W, desktop, noise_patch, type_char
from incanta.perception.capture.frame import (
    Frame, Grab, fit_size, grey_thumb, image_thumb, parse_ppm, ppm_array, ppm_image, raw_image,
)
from incanta.perception.capture.gate import ChangeGate, GateConfig, cell_means
from incanta.perception.screen import ScreenMap


def ppm(img: Image.Image, comment: bool = False) -> bytes:
    head = b"P6\n" + (b"# grim\n" if comment else b"") + f"{img.width} {img.height}\n255\n".encode()
    return head + img.tobytes()


# -- frame helpers -------------------------------------------------------------


def test_parse_ppm_with_comment_and_zero_copy_view():
    img = Image.new("RGB", (5, 3), (10, 20, 30))
    data = ppm(img, comment=True)
    w, h, off = parse_ppm(data)
    assert (w, h) == (5, 3) and data[off:off + 3] == bytes([10, 20, 30])
    assert ppm_array(data).shape == (3, 5, 3)
    assert ppm_image(data).getpixel((4, 2)) == (10, 20, 30)
    with pytest.raises(ValueError):
        parse_ppm(b"P3\n1 1\n255\n")


def test_grey_thumb_is_about_the_requested_width():
    th = image_thumb(desktop(), 320)
    assert th.dtype == np.uint8 and th.shape == (180, 320)
    assert grey_thumb(np.zeros((90, 160, 3), np.uint8), 320).shape == (90, 160)


def test_raw_image_reads_bgrx_with_stride_padding():
    w, h, stride = 3, 2, 16
    row = bytes([255, 0, 0, 0]) * w + b"\x00" * (stride - 4 * w)  # B=255 -> blue
    img = raw_image(row * h, w, h, stride, "BGRx")
    assert img.size == (3, 2) and img.getpixel((2, 1)) == (0, 0, 255)
    with pytest.raises(ValueError):
        raw_image(b"", 1, 1, 4, "NV12")


def test_fit_size():
    assert fit_size(1920, 1080, 1280) == (1280, 720, pytest.approx(2 / 3))
    assert fit_size(800, 600, 1280) == (800, 600, 1.0)


def test_frame_from_grab_maps_jpeg_pixels_back_to_screen():
    # A HiDPI monitor at x=1920: 2 image px per logical px, 2560x1440 logical.
    img = Image.new("RGB", (5120, 2880), (200, 10, 10))
    grab = Grab(img, ScreenMap(1920, 0, 2.0, 2.0), t=5.0, seq=3, backend="x")
    f = Frame.from_grab(grab, seq=1, kind="model", max_side=1280)
    assert (f.width, f.height) == (1280, 720)
    assert f.scale == pytest.approx(0.5)
    assert f.to_screen(640, 360) == (1920 + 1280, 720)   # centre of the monitor
    assert f.bounds() == (1920, 0, 2560, 1440)
    assert f._jpeg is None                               # lazy
    jpeg = f.jpeg
    assert jpeg[:2] == b"\xff\xd8"
    with Image.open(io.BytesIO(jpeg)) as im:
        assert im.size == (1280, 720)


def test_frame_freeze_drops_raw_pixels_and_still_decodes():
    f = Frame.from_grab(Grab(desktop(), ScreenMap(), 1.0), seq=1, kind="change")
    f.freeze()
    assert f._source is None and f.image().size == (1280, 720)
    again = f.with_meta(seq=2, t=3.0, kind="heartbeat")
    assert again.jpeg is f.jpeg and again.t == 3.0 and again.box is None


def test_frame_needs_pixels():
    with pytest.raises(ValueError):
        Frame(width=1, height=1, t=0, seq=0, scale=1, origin=(0, 0))


# -- gate ----------------------------------------------------------------------


def test_cell_means_handles_ragged_edges():
    d = np.ones((20, 33), dtype=np.int16)
    m = cell_means(d, 16)
    assert m.shape == (2, 3) and np.allclose(m, 1.0)


def thumb(img: Image.Image) -> np.ndarray:
    return image_thumb(img, 320)


def test_first_then_quiet_then_heartbeat():
    g = ChangeGate(GateConfig(heartbeat=2.0))
    base = thumb(desktop())
    assert g.feed(base, 0.0).kind == "first"
    assert g.feed(base, 0.25).kind is None
    assert g.feed(base, 2.1).kind == "heartbeat"
    assert g.tick(3.0).kind is None
    assert g.tick(4.2).kind == "heartbeat"


def test_a_single_typed_character_is_a_change_and_its_box_is_right():
    g = ChangeGate()
    screen = desktop()
    g.feed(thumb(screen), 0.0)
    d = g.feed(thumb(type_char(screen, 900, 500)), 0.25)
    assert d.kind == "change"
    x, y, w, h = d.box
    # Box is in thumbnail px (1920 -> 320, factor 6): the glyph at 900,500 is cell (150, 83).
    assert x <= 150 < x + w and y <= 83 < y + h and w <= 32 and h <= 32


def test_a_new_dialog_is_a_change_even_on_a_big_screen():
    g = ChangeGate()
    screen = desktop()
    g.feed(thumb(screen), 0.0)
    dialog = screen.copy()
    dialog.paste((90, 90, 90), (800, 400, 1100, 560))
    assert g.feed(thumb(dialog), 0.25).kind == "change"


def test_video_area_is_ignored_but_a_change_elsewhere_counts():
    g = ChangeGate()
    screen = desktop()
    video_box = (100, 100, 700, 450)
    t = 0.0
    g.feed(thumb(screen), t)
    kinds = []
    for i in range(12):
        t += 0.25
        kinds.append(g.feed(thumb(noise_patch(screen, video_box, i)), t).kind)
    # The first few ticks of a starting video are real changes; then it is busy and ignored.
    assert kinds[0] == "change"
    assert all(k in (None, "heartbeat") for k in kinds[7:])
    busy = g.busy_mask()
    assert busy is not None and busy.any()
    # A dialog in a still area while the video plays is reported.
    t += 0.25
    frame = noise_patch(screen, video_box, 99)
    frame.paste((30, 30, 30), (1300, 700, 1600, 900))
    d = g.feed(thumb(frame), t)
    assert d.kind == "change" and d.box[0] >= 1300 // 6 - 16


def test_end_of_a_video_is_not_a_change():
    g = ChangeGate()
    screen = desktop()
    box = (100, 100, 700, 450)
    g.feed(thumb(screen), 0.0)
    t = 0.0
    for i in range(12):
        t += 0.25
        g.feed(thumb(noise_patch(screen, box, i)), t)
    paused = noise_patch(screen, box, 11)   # last frame stays on screen
    kinds = []
    for _ in range(10):
        t += 0.25
        kinds.append(g.feed(thumb(paused), t).kind)
    assert "change" not in kinds


def test_slow_drift_adds_up_against_the_baseline():
    g = ChangeGate(GateConfig(threshold=1.0, cell_threshold=50.0, heartbeat=99))
    t = 0.0
    g.feed(np.full((180, 320), 100, np.uint8), t)
    kinds = []
    for step in range(1, 6):
        t += 0.25
        kinds.append(g.feed(np.full((180, 320), 100 + step // 2, np.uint8), t).kind)
    assert "change" in kinds
