"""Screen capture and OCR.

``capture()`` returns a ``PIL.Image`` whose pixels map onto *logical* input
coordinates (the space used by ``incanta.input`` and ``Window.x/y``). The mapping
is attached as ``img.info["incanta_map"]`` (a ``ScreenMap``) and also returned by
``capture_mapped()``.

Backends, first that works wins (``perception.capture.backend`` forces one):
  grim             wlroots / Hyprland / Sway   (native region support, ``-g``)
  gnome-screenshot GNOME (Wayland or X11)
  spectacle        KDE Plasma
  scrot / import   X11
  pillow           X11 via PIL.ImageGrab

When the frame ring (``incanta.perception.capture``) is running, captures
are served from it first: from memory for the portal stream, or one
uncompressed ``grim -t ppm`` instead of a PNG round trip. ``use_ring=False``
or ``capture.prefer_ring = false`` skips that.

Config:
  perception.capture.backend = "auto"
  perception.capture.logical = true      # grim -s 1: one image pixel == one logical pixel
"""

from __future__ import annotations

import io
import json
import logging
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Any

from PIL import Image

log = logging.getLogger("incanta.perception.screen")


@dataclass
class ScreenMap:
    """Maps image pixels <-> logical screen coordinates.

    logical = origin + pixel / scale
    """

    origin_x: int = 0
    origin_y: int = 0
    scale_x: float = 1.0
    scale_y: float = 1.0

    def to_logical(self, px: float, py: float) -> tuple[int, int]:
        return (round(self.origin_x + px / self.scale_x), round(self.origin_y + py / self.scale_y))

    def to_image(self, x: float, y: float) -> tuple[int, int]:
        return (round((x - self.origin_x) * self.scale_x), round((y - self.origin_y) * self.scale_y))

    def bbox_to_logical(self, bbox: tuple[float, float, float, float]) -> tuple[int, int, int, int]:
        x, y, w, h = bbox
        lx, ly = self.to_logical(x, y)
        return (lx, ly, round(w / self.scale_x), round(h / self.scale_y))

    def bbox_to_image(self, bbox: tuple[float, float, float, float]) -> tuple[int, int, int, int]:
        x, y, w, h = bbox
        ix, iy = self.to_image(x, y)
        return (ix, iy, round(w * self.scale_x), round(h * self.scale_y))

    def scaled(self, factor: float) -> "ScreenMap":
        """Mapping for the same image resized by ``factor``."""
        return ScreenMap(self.origin_x, self.origin_y, self.scale_x * factor, self.scale_y * factor)


class CaptureError(RuntimeError):
    pass


def _cfg(key: str, default: Any) -> Any:
    try:
        from incanta.config import get_config

        return get_config().get(key, default)
    except Exception:  # noqa: BLE001
        return default


# ---------------------------------------------------------------------------
# Layout (logical rectangles)
# ---------------------------------------------------------------------------


@dataclass
class Rect:
    x: int
    y: int
    width: int
    height: int
    scale: float = 1.0
    name: str = ""
    focused: bool = False

    def geometry(self) -> str:
        return f"{self.x},{self.y} {self.width}x{self.height}"


def monitors() -> list[Rect]:
    """Monitors in logical coordinates. Uses the desktop adapter, else hyprctl, else nothing."""
    if shutil.which("hyprctl") and os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        # hyprctl reports physical width/height; logical = physical / scale.
        try:
            out = subprocess.run(["hyprctl", "monitors", "-j"], capture_output=True, text=True, timeout=2).stdout
            res = []
            for m in json.loads(out):
                scale = float(m.get("scale") or 1.0)
                w, h = int(m["width"]), int(m["height"])
                if int(m.get("transform", 0)) % 2 == 1:
                    w, h = h, w
                res.append(Rect(int(m["x"]), int(m["y"]), round(w / scale), round(h / scale), scale, m.get("name", ""), bool(m.get("focused"))))
            if res:
                return res
        except Exception:  # noqa: BLE001
            log.debug("hyprctl monitors failed", exc_info=True)
    try:
        from incanta.desktop import get_desktop

        mons = get_desktop().monitors()
        return [Rect(m.x, m.y, m.width, m.height, m.scale, m.name, m.focused) for m in mons]
    except Exception:  # noqa: BLE001
        return []


def _layout_rect() -> Rect | None:
    mons = monitors()
    if not mons:
        return None
    x0 = min(m.x for m in mons)
    y0 = min(m.y for m in mons)
    x1 = max(m.x + m.width for m in mons)
    y1 = max(m.y + m.height for m in mons)
    return Rect(x0, y0, x1 - x0, y1 - y0, max(m.scale for m in mons))


def _window_rect(window: Any) -> Rect:
    if isinstance(window, Rect):
        return window
    if window == "active" or window is True:
        from incanta.desktop import get_desktop

        window = get_desktop().active_window()
        if window is None:
            raise CaptureError("no active window")
    return Rect(int(window.x), int(window.y), int(window.width), int(window.height))


def _monitor_rect(monitor: Any) -> Rect:
    mons = monitors()
    if not mons:
        raise CaptureError("monitor layout unknown")
    if monitor in (None, "focused", True):
        return next((m for m in mons if m.focused), mons[0])
    if isinstance(monitor, int):
        return mons[monitor]
    for m in mons:
        if m.name == monitor:
            return m
    raise CaptureError(f"no monitor named {monitor!r}")


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------


def _session() -> str:
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") or os.environ.get("SWAYSOCK"):
        return "wlroots"
    desk = (os.environ.get("XDG_CURRENT_DESKTOP", "") + ":" + os.environ.get("DESKTOP_SESSION", "")).lower()
    if "gnome" in desk:
        return "gnome"
    if "kde" in desk or "plasma" in desk:
        return "kde"
    if os.environ.get("WAYLAND_DISPLAY"):
        return "wlroots"  # river, labwc, niri, wayfire...: grim usually works
    return "x11"


def backend_order() -> list[str]:
    forced = _cfg("perception.capture.backend", "auto")
    if forced and forced != "auto":
        return [forced]
    return {
        "wlroots": ["grim", "gnome-screenshot", "spectacle"],
        "gnome": ["gnome-screenshot", "grim", "pillow"],
        "kde": ["spectacle", "grim", "pillow"],
        "x11": ["scrot", "import", "pillow", "grim"],
    }[_session()]


def available_backends() -> list[str]:
    out = []
    for b in ["grim", "gnome-screenshot", "spectacle", "scrot", "import"]:
        if shutil.which(b):
            out.append(b)
    if os.environ.get("DISPLAY"):
        out.append("pillow")
    return out


def _run_to_file(cmd: list[str], path: str, timeout: float = 10) -> Image.Image:
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0 or not os.path.exists(path) or os.path.getsize(path) == 0:
        raise CaptureError(f"{cmd[0]} failed: {(proc.stderr or proc.stdout).strip()[:200]}")
    with Image.open(path) as im:
        im.load()
        return im.convert("RGB")


def _grab(backend: str, region: Rect | None) -> tuple[Image.Image, bool]:
    """Return (image, already_cropped)."""
    if backend != "pillow" and not shutil.which(backend):
        raise CaptureError(f"{backend} not installed")
    fd, path = tempfile.mkstemp(prefix="incanta-shot-", suffix=".png")
    os.close(fd)
    try:
        if backend == "grim":
            cmd = ["grim", "-t", "png", "-l", "1"]
            if _cfg("perception.capture.logical", True):
                cmd += ["-s", "1"]
            if region is not None:
                cmd += ["-g", region.geometry()]
            return _run_to_file(cmd + [path], path), True
        if backend == "gnome-screenshot":
            return _run_to_file(["gnome-screenshot", "-f", path], path), False
        if backend == "spectacle":
            return _run_to_file(["spectacle", "-b", "-n", "-f", "-o", path], path, timeout=15), False
        if backend == "scrot":
            os.unlink(path)
            return _run_to_file(["scrot", "-o", path], path), False
        if backend == "import":
            return _run_to_file(["import", "-window", "root", path], path), False
        if backend == "pillow":
            from PIL import ImageGrab

            return ImageGrab.grab(all_screens=True).convert("RGB"), False
        raise CaptureError(f"unknown capture backend {backend!r}")
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _from_ring(target: Rect | None) -> tuple[Image.Image, ScreenMap] | None:
    """Fresh pixels from the running frame ring, or None (not running, not covered)."""
    if not _cfg("capture.prefer_ring", True):
        return None
    try:
        from incanta.perception.capture import current_ring
    except Exception:  # noqa: BLE001
        return None
    ring = current_ring()
    if ring is None:
        return None
    region = target if target is not None else _layout_rect()
    if region is None:
        return None
    grab = ring.snapshot(region)
    if grab is None:
        return None
    img = grab.image
    img.info["incanta_map"] = grab.smap
    img.info["incanta_backend"] = f"ring:{grab.backend}"
    return img, grab.smap


def capture_mapped(region: Any = None, window: Any = None, monitor: Any = None,
                   use_ring: bool = True) -> tuple[Image.Image, ScreenMap]:
    """Capture and return ``(image, mapping)``.

    Args:
        region: ``(x, y, w, h)`` in logical coords, or a ``"x,y wxh"`` string.
        window: a ``Window`` (from incanta.desktop), or ``"active"``.
        monitor: monitor name, index, or ``"focused"``.
        use_ring: serve from the running frame ring when it covers the target.
    """
    target: Rect | None = None
    if region is not None:
        if isinstance(region, str):
            pos, _, size = region.strip().partition(" ")
            x, y = (int(v) for v in pos.split(","))
            w, h = (int(v) for v in size.split("x"))
            target = Rect(x, y, w, h)
        elif isinstance(region, Rect):
            target = region
        else:
            x, y, w, h = (int(v) for v in region)
            target = Rect(x, y, w, h)
    elif window is not None:
        target = _window_rect(window)
    elif monitor is not None:
        target = _monitor_rect(monitor)

    if use_ring:
        hit = _from_ring(target)
        if hit is not None:
            return hit

    errors = []
    for backend in backend_order():
        try:
            img, cropped = _grab(backend, target)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{backend}: {e}")
            continue
        layout = _layout_rect()
        if target is not None and not cropped:
            # Full-screen backend: crop in image space.
            lw = layout.width if layout else img.width
            s = img.width / lw if lw else 1.0
            ox, oy = (layout.x, layout.y) if layout else (0, 0)
            box = (round((target.x - ox) * s), round((target.y - oy) * s),
                   round((target.x - ox + target.width) * s), round((target.y - oy + target.height) * s))
            img = img.crop(box)
        ref = target or layout
        if ref is not None and ref.width and ref.height:
            smap = ScreenMap(ref.x, ref.y, img.width / ref.width, img.height / ref.height)
        else:
            smap = ScreenMap()
        img.info["incanta_map"] = smap
        img.info["incanta_backend"] = backend
        return img, smap
    raise CaptureError("screenshot failed: " + "; ".join(errors) if errors else "no capture backend")


def capture(region: Any = None, window: Any = None, monitor: Any = None, use_ring: bool = True) -> Image.Image:
    """Capture the screen (or a region/window/monitor). ``img.info["incanta_map"]`` holds the ScreenMap."""
    return capture_mapped(region=region, window=window, monitor=monitor, use_ring=use_ring)[0]


def get_map(img: Image.Image) -> ScreenMap:
    return img.info.get("incanta_map") or ScreenMap()


# ---------------------------------------------------------------------------
# Encoding
# ---------------------------------------------------------------------------


def downscale(img: Image.Image, max_side: int = 1568) -> tuple[Image.Image, float]:
    """Resize so the longest side is ``max_side``. Returns (image, factor)."""
    longest = max(img.size)
    if not max_side or longest <= max_side:
        return img, 1.0
    f = max_side / longest
    out = img.resize((max(1, round(img.width * f)), max(1, round(img.height * f))), Image.LANCZOS)
    out.info.update(img.info)
    if "incanta_map" in img.info:
        out.info["incanta_map"] = img.info["incanta_map"].scaled(f)
    return out, f


def to_png_bytes(img: Image.Image, max_side: int = 1568) -> bytes:
    img, _ = downscale(img, max_side)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=False, compress_level=3)
    return buf.getvalue()


def to_data_url(img: Image.Image, max_side: int = 1568, fmt: str = "png") -> str:
    import base64

    if fmt == "jpeg":
        img, _ = downscale(img, max_side)
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="JPEG", quality=85)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    return "data:image/png;base64," + base64.b64encode(to_png_bytes(img, max_side)).decode()


# ---------------------------------------------------------------------------
# OCR (tesseract CLI; optional)
# ---------------------------------------------------------------------------


@dataclass
class OcrWord:
    text: str
    bbox: tuple[int, int, int, int]  # image pixels
    conf: float
    line: tuple[int, int, int]       # (block, paragraph, line) ids


def ocr_available() -> tuple[bool, str]:
    exe = _cfg("perception.ocr.tesseract", "tesseract")
    if not _cfg("perception.ocr.enabled", True):
        return False, "OCR disabled (perception.ocr.enabled = false)"
    if not shutil.which(exe):
        return False, "tesseract is not installed (sudo pacman -S tesseract tesseract-data-eng / apt install tesseract-ocr)"
    return True, ""


def _tesseract(img: Image.Image, fmt: str) -> str:
    exe = _cfg("perception.ocr.tesseract", "tesseract")
    lang = _cfg("perception.ocr.lang", "eng")
    buf = io.BytesIO()
    img.convert("L").save(buf, format="PNG")
    cmd = [exe, "stdin", "stdout", "-l", lang, "--psm", str(_cfg("perception.ocr.psm", 11))]
    if fmt == "tsv":
        cmd.append("tsv")
    proc = subprocess.run(cmd, input=buf.getvalue(), capture_output=True, timeout=float(_cfg("perception.ocr.timeout", 20)))
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode(errors="replace")[:200])
    return proc.stdout.decode(errors="replace")


def _prep(img: Image.Image) -> tuple[Image.Image, float]:
    # Tesseract is much better on upscaled UI text (small fonts).
    f = 2.0 if max(img.size) < 2200 else 1.0
    if f != 1.0:
        img = img.resize((round(img.width * f), round(img.height * f)), Image.LANCZOS)
    return img, f


def ocr(img: Image.Image) -> str | None:
    """Plain OCR text, or None when tesseract isn't available (see ``ocr_available()``)."""
    ok, why = ocr_available()
    if not ok:
        log.debug("ocr unavailable: %s", why)
        return None
    words = ocr_words(img)
    if words is None:
        return None
    return words_to_text(words)


def ocr_words(img: Image.Image) -> list[OcrWord] | None:
    ok, _ = ocr_available()
    if not ok:
        return None
    big, f = _prep(img)
    try:
        tsv = _tesseract(big, "tsv")
    except Exception as e:  # noqa: BLE001
        log.warning("tesseract failed: %s", e)
        return None
    return parse_tsv(tsv, f)


def parse_tsv(tsv: str, factor: float = 1.0, min_conf: float = 30.0) -> list[OcrWord]:
    words: list[OcrWord] = []
    lines = tsv.splitlines()
    if not lines:
        return words
    header = lines[0].split("\t")
    idx = {k: i for i, k in enumerate(header)}
    for row in lines[1:]:
        cols = row.split("\t")
        if len(cols) < len(header):
            continue
        text = cols[idx["text"]].strip()
        if not text:
            continue
        try:
            conf = float(cols[idx["conf"]])
        except ValueError:
            conf = -1
        if conf < min_conf:
            continue
        x, y, w, h = (int(int(cols[idx[k]]) / factor) for k in ("left", "top", "width", "height"))
        line = (int(cols[idx["block_num"]]), int(cols[idx["par_num"]]), int(cols[idx["line_num"]]))
        words.append(OcrWord(text, (x, y, w, h), conf, line))
    return words


def words_to_text(words: list[OcrWord]) -> str:
    out: list[str] = []
    cur = None
    buf: list[str] = []
    for w in words:
        if w.line != cur:
            if buf:
                out.append(" ".join(buf))
            buf, cur = [], w.line
        buf.append(w.text)
    if buf:
        out.append(" ".join(buf))
    return "\n".join(out)


def ocr_find(words: list[OcrWord], query: str) -> list[tuple[float, tuple[int, int, int, int], str]]:
    """Find a phrase in OCR words. Returns [(score, bbox_image_px, text)] best first."""
    from rapidfuzz import fuzz

    q = query.lower().strip()
    nq = max(1, len(q.split()))
    # Group by line, then slide a window of nq..nq+1 words.
    lines: dict[tuple[int, int, int], list[OcrWord]] = {}
    for w in words:
        lines.setdefault(w.line, []).append(w)
    hits = []
    for ws in lines.values():
        for n in {nq, nq + 1, max(1, nq - 1)}:
            for i in range(0, max(1, len(ws) - n + 1)):
                seg = ws[i : i + n]
                if not seg:
                    continue
                text = " ".join(s.text for s in seg)
                score = fuzz.ratio(q, text.lower())
                if q in text.lower():
                    score = max(score, 90 + 10 * len(q) / max(len(text), 1))
                if score >= 70:
                    x0 = min(s.bbox[0] for s in seg)
                    y0 = min(s.bbox[1] for s in seg)
                    x1 = max(s.bbox[0] + s.bbox[2] for s in seg)
                    y1 = max(s.bbox[1] + s.bbox[3] for s in seg)
                    hits.append((float(score), (x0, y0, x1 - x0, y1 - y0), text))
    hits.sort(key=lambda h: -h[0])
    return hits
