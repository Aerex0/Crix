"""Set-of-marks: number the clickable things on a screenshot.

A vision LLM is bad at outputting pixel coordinates but good at reading a
number off a label. ``build_marks()`` draws high-contrast numbered boxes over
candidate elements and keeps ``mark -> Mark(x, y, bbox, label)`` so a reply
like "7" becomes a precise click.

Element sources, best first:
  1. AT-SPI bboxes (exact, with names/roles)
  2. a fast numpy detector: gradient edges -> merged blobs -> boxes
     (catches buttons, icons and text lines in apps without a11y)

Config:
  perception.marks.max = 80          # most marks drawn on one image
  perception.marks.min_size = 10     # smallest box side (logical px)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from incanta.perception.screen import ScreenMap, get_map


@dataclass
class Mark:
    n: int
    x: int                                 # click point, logical screen coords
    y: int
    bbox: tuple[int, int, int, int]        # logical screen coords
    label: str = ""
    role: str = ""
    source: str = "cv"                     # "atspi" | "cv" | "ocr"
    element_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"n": self.n, "x": self.x, "y": self.y, "bbox": list(self.bbox), "label": self.label,
                "role": self.role, "source": self.source, "element_id": self.element_id}


@dataclass
class MarkSet:
    image: Image.Image                      # annotated image (same pixel size as the source)
    marks: dict[int, Mark] = field(default_factory=dict)
    mapping: ScreenMap = field(default_factory=ScreenMap)

    def legend(self, limit: int = 80) -> str:
        lines = []
        for m in list(self.marks.values())[:limit]:
            desc = f"{m.role} " if m.role else ""
            lines.append(f"{m.n}: {desc}{m.label!r}" if m.label else f"{m.n}: {desc or 'region'}".strip())
        return "\n".join(lines)


def _cfg(key: str, default: Any) -> Any:
    try:
        from incanta.config import get_config

        return get_config().get(key, default)
    except Exception:  # noqa: BLE001
        return default


# ---------------------------------------------------------------------------
# CV detector
# ---------------------------------------------------------------------------


def _label_runs(mask: np.ndarray) -> list[tuple[int, int, int, int, int]]:
    """Connected components of a boolean mask via run-length union-find.

    Returns [(x0, y0, x1, y1, area)] with exclusive x1/y1, in mask pixels.
    """
    h, w = mask.shape
    parent: list[int] = []

    def find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    runs: list[tuple[int, int, int]] = []  # (row, start, end)
    prev: list[int] = []  # run indices in previous row
    padded = np.zeros((h, w + 2), dtype=np.int8)
    padded[:, 1:-1] = mask
    d = np.diff(padded, axis=1)
    for y in range(h):
        starts = np.flatnonzero(d[y] == 1)
        ends = np.flatnonzero(d[y] == -1)
        cur: list[int] = []
        j = 0
        for s, e in zip(starts.tolist(), ends.tolist()):
            idx = len(runs)
            runs.append((y, s, e))
            parent.append(idx)
            cur.append(idx)
            # Overlap with runs on the previous row (8-connectivity).
            while j < len(prev) and runs[prev[j]][2] < s:
                j += 1
            k = j
            while k < len(prev) and runs[prev[k]][1] <= e:
                ra, rb = find(idx), find(prev[k])
                if ra != rb:
                    parent[ra] = rb
                k += 1
        prev = cur
    boxes: dict[int, list[int]] = {}
    for i, (y, s, e) in enumerate(runs):
        r = find(i)
        b = boxes.get(r)
        if b is None:
            boxes[r] = [s, y, e, y + 1, e - s]
        else:
            b[0] = min(b[0], s)
            b[1] = min(b[1], y)
            b[2] = max(b[2], e)
            b[3] = max(b[3], y + 1)
            b[4] += e - s
    return [tuple(b) for b in boxes.values()]  # type: ignore[misc]


def _dilate(mask: np.ndarray, rx: int, ry: int) -> np.ndarray:
    out = mask.copy()
    for dx in range(1, rx + 1):
        out[:, dx:] |= mask[:, :-dx]
        out[:, :-dx] |= mask[:, dx:]
    m2 = out.copy()
    for dy in range(1, ry + 1):
        out[dy:, :] |= m2[:-dy, :]
        out[:-dy, :] |= m2[dy:, :]
    return out


def detect_boxes(img: Image.Image, max_boxes: int = 150, min_size: int = 10) -> list[tuple[int, int, int, int]]:
    """Find UI-element-ish boxes in *image pixels* using edge blobs.

    Text runs merge horizontally into lines; icons and buttons become blobs.
    Pure numpy, ~50-150 ms on a 1080p screenshot.
    """
    g = np.asarray(img.convert("L"), dtype=np.int16)
    H, W = g.shape
    # Work at reduced resolution for speed.
    f = 2 if max(W, H) > 1200 else 1
    if f > 1:
        g = g[: H - H % f, : W - W % f].reshape(H // f, f, W // f, f).mean(axis=(1, 3)).astype(np.int16)
    gx = np.abs(np.diff(g, axis=1, prepend=g[:, :1]))
    gy = np.abs(np.diff(g, axis=0, prepend=g[:1, :]))
    edges = (gx + gy) > 40
    mask = _dilate(edges, rx=max(2, 6 // f), ry=max(1, 2 // f))
    comps = _label_runs(mask)
    boxes = []
    ms = max(3, min_size // f)
    for x0, y0, x1, y1, area in comps:
        w, h = x1 - x0, y1 - y0
        if w < ms or h < max(3, ms // 2):
            continue
        mh, mw = mask.shape
        thin = h <= 0.06 * mh  # a text line may span the whole width
        if (w > 0.6 * mw and not thin) or w > 0.97 * mw or h > 0.35 * mh:
            continue  # panels, page backgrounds
        if w < 3 * ms and h < 3 * ms and (x0 <= 1 or y0 <= 1 or x1 >= mw - 1 or y1 >= mh - 1):
            continue  # window-border / rounded-corner fragments
        if w / max(h, 1) > 40:
            continue  # separators
        fill = area / float(w * h)
        if fill < 0.08:
            continue  # hollow frames: their content is detected separately
        boxes.append((x0 * f, y0 * f, w * f, h * f))
    # Prefer mid-sized, roughly-button-shaped boxes; drop near-duplicates.
    boxes.sort(key=lambda b: (b[1] // 12, b[0]))
    return _dedupe(boxes)[:max_boxes]


def _iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ax1, ay1, bx1, by1 = a[0] + a[2], a[1] + a[3], b[0] + b[2], b[1] + b[3]
    ix = max(0, min(ax1, bx1) - max(a[0], b[0]))
    iy = max(0, min(ay1, by1) - max(a[1], b[1]))
    inter = ix * iy
    if not inter:
        return 0.0
    return inter / float(a[2] * a[3] + b[2] * b[3] - inter)


def _contains(outer: tuple[int, int, int, int], inner: tuple[int, int, int, int]) -> bool:
    return (outer[0] <= inner[0] and outer[1] <= inner[1]
            and outer[0] + outer[2] >= inner[0] + inner[2] and outer[1] + outer[3] >= inner[1] + inner[3])


def _dedupe(boxes: list[tuple[int, int, int, int]], thresh: float = 0.5) -> list[tuple[int, int, int, int]]:
    kept: list[tuple[int, int, int, int]] = []
    for b in boxes:
        if any(_iou(b, k) > thresh for k in kept):
            continue
        kept.append(b)
    return kept


# ---------------------------------------------------------------------------
# Drawing
# ---------------------------------------------------------------------------

_PALETTE = [(230, 25, 75), (0, 130, 200), (245, 130, 48), (60, 180, 75), (145, 30, 180), (0, 128, 128), (170, 110, 40), (128, 0, 0)]


def _font(size: int) -> ImageFont.ImageFont:
    for path in ("/usr/share/fonts/TTF/DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                 "/usr/share/fonts/noto/NotoSans-Bold.ttf", "/usr/share/fonts/liberation/LiberationSans-Bold.ttf"):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # very old Pillow
        return ImageFont.load_default()


def draw_marks(img: Image.Image, boxes: list[tuple[int, tuple[int, int, int, int]]]) -> Image.Image:
    """Draw numbered boxes. ``boxes`` = [(n, (x, y, w, h) in image px)]."""
    out = img.convert("RGB").copy()
    draw = ImageDraw.Draw(out, "RGBA")
    size = max(11, min(22, round(out.height / 70)))
    font = _font(size)
    taken: list[tuple[int, int, int, int]] = []
    for n, (x, y, w, h) in boxes:
        color = _PALETTE[n % len(_PALETTE)]
        draw.rectangle([x, y, x + w - 1, y + h - 1], outline=color + (255,), width=2)
        text = str(n)
        tb = draw.textbbox((0, 0), text, font=font)
        tw, th = tb[2] - tb[0] + 6, tb[3] - tb[1] + 4
        # Label above-left of the box; move inside/below if it collides or leaves the image.
        cands = [(x, y - th), (x, y), (x + w - tw, y - th), (x, y + h), (x + w - tw, y + h - th)]
        lx, ly = cands[0]
        for cx, cy in cands:
            cx = max(0, min(cx, out.width - tw))
            cy = max(0, min(cy, out.height - th))
            r = (cx, cy, tw, th)
            if not any(_iou(r, t) > 0.05 for t in taken):
                lx, ly = cx, cy
                break
        else:
            lx, ly = max(0, min(lx, out.width - tw)), max(0, min(ly, out.height - th))
        taken.append((lx, ly, tw, th))
        draw.rectangle([lx, ly, lx + tw, ly + th], fill=color + (255,))
        draw.text((lx + 3 - tb[0], ly + 2 - tb[1]), text, fill=(255, 255, 255, 255), font=font, stroke_width=1, stroke_fill=(0, 0, 0, 255))
    return out


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------


def build_marks(img: Image.Image, elements: list[Any] | None = None, *, use_cv: bool | None = None,
                max_marks: int | None = None, region: tuple[int, int, int, int] | None = None) -> MarkSet:
    """Number candidate elements on ``img``.

    Args:
        img: screenshot from ``screen.capture`` (carries its ScreenMap).
        elements: AT-SPI ``Element`` list (logical bboxes). If given and non-empty
            they are used; CV boxes are added only where nothing was found
            (when ``use_cv`` is None) or always (``use_cv=True``).
    """
    smap = get_map(img)
    max_marks = int(max_marks or _cfg("perception.marks.max", 80))
    min_size = int(_cfg("perception.marks.min_size", 10))
    W, H = img.size
    cands: list[tuple[tuple[int, int, int, int], str, str, str, str | None]] = []  # (img bbox, label, role, source, eid)
    for el in elements or []:
        ib = smap.bbox_to_image(el.bbox)
        x, y, w, h = ib
        x0, y0, x1, y1 = max(0, x), max(0, y), min(W, x + w), min(H, y + h)
        if x1 - x0 < 4 or y1 - y0 < 4:
            continue
        if (x1 - x0) * (y1 - y0) > 0.5 * W * H:
            continue  # whole-window containers aren't useful marks
        cands.append(((x0, y0, x1 - x0, y1 - y0), el.label, el.role, "atspi", el.id))
    # Prefer leaf-ish elements: drop a candidate that fully contains 2+ others.
    if cands:
        boxes_only = [c[0] for c in cands]
        filtered = []
        for i, c in enumerate(cands):
            inner = sum(1 for j, b in enumerate(boxes_only) if j != i and _contains(c[0], b) and b != c[0])
            if inner >= 2 and c[2] not in {"entry", "text", "combo box"}:
                continue
            filtered.append(c)
        cands = filtered
    if use_cv or (use_cv is None and len(cands) < 3):
        cv = detect_boxes(img, max_boxes=max_marks * 2, min_size=round(min_size * smap.scale_x))
        have = [c[0] for c in cands]
        for b in cv:
            if any(_iou(b, h_) > 0.3 or _contains(h_, b) for h_ in have):
                continue
            cands.append((b, "", "", "cv", None))
    if region is not None:
        rx, ry, rw, rh = smap.bbox_to_image(region)
        cands = [c for c in cands if _iou(c[0], (rx, ry, rw, rh)) > 0 or _contains((rx, ry, rw, rh), c[0])]
    # Reading order.
    cands.sort(key=lambda c: (c[0][1] // 16, c[0][0]))
    cands = cands[:max_marks]
    marks: dict[int, Mark] = {}
    drawn = []
    for i, (b, label, role, source, eid) in enumerate(cands, start=1):
        lb = smap.bbox_to_logical(b)
        cx, cy = smap.to_logical(b[0] + b[2] / 2, b[1] + b[3] / 2)
        marks[i] = Mark(i, cx, cy, lb, label, role, source, eid)
        drawn.append((i, b))
    annotated = draw_marks(img, drawn)
    annotated.info["incanta_map"] = smap
    return MarkSet(annotated, marks, smap)


def store(ctx: Any, ms: MarkSet) -> None:
    """Keep the mark map on the session so ``click_mark(n)`` works next turn."""
    if ctx is None:
        return
    ctx.state["marks"] = {n: m.to_dict() for n, m in ms.marks.items()}


def lookup(ctx: Any, n: int) -> Mark | None:
    data = (getattr(ctx, "state", None) or {}).get("marks") or {}
    d = data.get(n) or data.get(str(n))
    if not d:
        return None
    return Mark(int(d["n"]), int(d["x"]), int(d["y"]), tuple(d["bbox"]), d.get("label", ""), d.get("role", ""),  # type: ignore[arg-type]
                d.get("source", "cv"), d.get("element_id"))
