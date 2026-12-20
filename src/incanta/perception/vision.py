"""Grounding: turn "the blue Send button" into a screen coordinate.

``locate()`` tries, cheapest and most precise first:
  (a) AT-SPI fuzzy match on names/descriptions/values
  (b) OCR text match (only if tesseract is installed)
  (c) set-of-marks: a vision LLM picks a numbered box
  (d) direct coordinates from a vision LLM (0-1000 normalised, boxes or points)

``describe()`` answers questions about the screen with the vision model.

Config:
  perception.vision.enabled = true          # allow vision-LLM steps (c), (d) and describe()
  perception.vision.scope = "window"        # "window" (focused window) | "screen"
  perception.vision.max_side = 1568
  perception.vision.coords = "auto"         # "auto" | "norm1000" | "pixels"
  perception.locate.atspi_min_score = 80
  perception.locate.ocr_min_score = 80
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from PIL import Image

from incanta.perception import screen
from incanta.perception.screen import ScreenMap, get_map

log = logging.getLogger("incanta.perception.vision")


def _cfg(key: str, default: Any) -> Any:
    try:
        from incanta.config import get_config

        return get_config().get(key, default)
    except Exception:  # noqa: BLE001
        return default


@dataclass
class Target:
    x: int                                         # logical click point
    y: int
    bbox: tuple[int, int, int, int] | None = None  # logical
    source: str = ""                               # "atspi" | "ocr" | "marks" | "coords"
    label: str = ""
    confidence: float = 0.0                        # 0-1
    element: Any = None                            # atspi.Element when source == "atspi"
    mark: int | None = None
    note: str = ""

    def describe(self) -> str:
        what = f"'{self.label}'" if self.label else "target"
        return f"{what} at {self.x},{self.y} (via {self.source}, {self.confidence:.0%})"


class NotFound(LookupError):
    pass


# ---------------------------------------------------------------------------
# Parsing helpers (pure; unit tested)
# ---------------------------------------------------------------------------


def parse_mark_reply(text: str, valid: set[int] | None = None) -> int | None:
    """Pull the mark number out of a model reply like "7", "Mark 7.", '{"mark": 7}'."""
    if not text:
        return None
    t = text.strip()
    if re.search(r"\b(none|no match|not (?:visible|found|present))\b", t, re.I) and not re.search(r"\d", t):
        return None
    try:
        d = json.loads(_strip_fence(t))
        if isinstance(d, dict):
            for k in ("mark", "number", "id", "n", "answer"):
                if k in d and d[k] is not None:
                    n = int(d[k])
                    return n if (valid is None or n in valid) else None
        elif isinstance(d, int):
            return d if (valid is None or d in valid) else None
    except Exception:  # noqa: BLE001
        pass
    m = re.search(r"(?:mark|number|box|label|#)\s*[:#]?\s*(\d{1,3})", t, re.I) or re.search(r"\b(\d{1,3})\b", t)
    if not m:
        return None
    n = int(m.group(1))
    return n if (valid is None or n in valid) else None


def _strip_fence(t: str) -> str:
    t = t.strip()
    if t.startswith("```"):
        t = re.sub(r"^```\w*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    return t


def parse_coords_reply(text: str, width: int, height: int, mode: str = "auto") -> tuple[int, int, tuple[int, int, int, int] | None] | None:
    """Parse a point or box from a vision model reply into *image pixel* coords.

    Understands: {"x":..,"y":..}, {"point":[x,y]}, {"bbox":[x1,y1,x2,y2]}, "(x, y)",
    "[x1, y1, x2, y2]", Qwen "<box>(x1,y1),(x2,y2)</box>", Gemini "box_2d": [ymin, xmin, ymax, xmax]
    (all 0-1000), and 0-1 fractions.
    """
    if not text:
        return None
    t = _strip_fence(text)
    nums: list[float] | None = None
    yx = False
    try:
        d = json.loads(t)
        if isinstance(d, list) and d and isinstance(d[0], dict):
            d = d[0]
        if isinstance(d, dict):
            if "box_2d" in d:
                nums, yx = [float(v) for v in d["box_2d"]], True
            elif "x" in d and "y" in d:
                nums = [float(d["x"]), float(d["y"])]
            else:
                for k in ("bbox", "box", "bbox_2d", "point", "point_2d", "coordinates", "click"):
                    if k in d and isinstance(d[k], (list, tuple)):
                        nums = [float(v) for v in d[k]]
                        break
        elif isinstance(d, list) and all(isinstance(v, (int, float)) for v in d):
            nums = [float(v) for v in d]
    except Exception:  # noqa: BLE001
        pass
    if nums is None:
        if "box_2d" in t:
            yx = True
        found = re.findall(r"-?\d+(?:\.\d+)?", t)
        if len(found) >= 2:
            nums = [float(v) for v in found[:4]] if len(found) >= 4 else [float(v) for v in found[:2]]
    if not nums or len(nums) < 2:
        return None
    if len(nums) >= 4:
        if yx:
            y1, x1, y2, x2 = nums[:4]
        else:
            x1, y1, x2, y2 = nums[:4]
        pts = [x1, y1, x2, y2]
    else:
        pts = nums[:2]
        if yx:
            pts = [pts[1], pts[0]]
    if mode == "pixels":
        conv = lambda v, s: v  # noqa: E731
    elif mode == "norm1000":
        conv = lambda v, s: v / 1000.0 * s  # noqa: E731
    else:
        if all(0 <= v <= 1.0 for v in pts):
            conv = lambda v, s: v * s  # noqa: E731
        elif all(0 <= v <= 1000 for v in pts) and not (max(pts) > 1000):
            conv = lambda v, s: v / 1000.0 * s  # noqa: E731
        else:
            conv = lambda v, s: v  # noqa: E731
    if len(pts) == 4:
        x1, y1, x2, y2 = conv(pts[0], width), conv(pts[1], height), conv(pts[2], width), conv(pts[3], height)
        if x2 < x1:
            x1, x2 = x2, x1
        if y2 < y1:
            y1, y2 = y2, y1
        bx = (round(x1), round(y1), max(1, round(x2 - x1)), max(1, round(y2 - y1)))
        return (round((x1 + x2) / 2), round((y1 + y2) / 2), bx)
    x, y = conv(pts[0], width), conv(pts[1], height)
    if not (0 <= x <= width and 0 <= y <= height):
        return None
    return (round(x), round(y), None)


# ---------------------------------------------------------------------------
# LLM plumbing
# ---------------------------------------------------------------------------


def vision_enabled() -> bool:
    return bool(_cfg("perception.vision.enabled", True))


def _image_part(img: Image.Image) -> tuple[dict[str, Any], float]:
    max_side = int(_cfg("perception.vision.max_side", 1568))
    small, f = screen.downscale(img, max_side)
    url = screen.to_data_url(small, max_side=0)
    return {"type": "image_url", "image_url": {"url": url}}, f


async def _ask_vision(prompt: str, img: Image.Image, system: str | None = None, max_tokens: int = 300) -> tuple[str, float]:
    from incanta.brain.llm import get_llm

    part, f = await asyncio.to_thread(_image_part, img)
    msgs: list[dict[str, Any]] = []
    if system:
        msgs.append({"role": "system", "content": system})
    msgs.append({"role": "user", "content": [{"type": "text", "text": prompt}, part]})
    resp = await get_llm("vision").chat(msgs, temperature=0.0, max_tokens=max_tokens)
    return (resp.choices[0].message.content or "").strip(), f


# ---------------------------------------------------------------------------
# Capture scope
# ---------------------------------------------------------------------------


def capture_scope(scope: str | None = None) -> tuple[Image.Image, Any]:
    """Capture the focused window (default) or whole screen. Returns (image, window|None)."""
    from incanta.perception import atspi

    scope = scope or _cfg("perception.vision.scope", "window")
    win = None
    if scope == "window":
        win = atspi.active_window()
        if win is not None and getattr(win, "width", 0) > 50 and getattr(win, "height", 0) > 50:
            try:
                return screen.capture(window=win), win
            except Exception:  # noqa: BLE001
                log.debug("window capture failed; using full screen", exc_info=True)
    return screen.capture(), win


# ---------------------------------------------------------------------------
# Grounding pipeline
# ---------------------------------------------------------------------------


async def locate_atspi(description: str, role: str | None = None, app: str | None = None,
                       elements: list[Any] | None = None) -> Target | None:
    from incanta.perception import atspi

    if elements is None:
        snap = await asyncio.to_thread(atspi.snapshot_full, app)
        elements = snap.elements if snap.ok else []
    if not elements:
        return None
    scored = atspi.find_scored(description, elements, role=role)
    if not scored:
        return None
    best, el = scored[0]
    min_score = float(_cfg("perception.locate.atspi_min_score", 80))
    if best < min_score:
        return None
    runner = scored[1][0] if len(scored) > 1 else 0.0
    conf = min(1.0, best / 100) * (0.85 if best - runner < 3 else 1.0)
    x, y = el.center
    return Target(x, y, el.bbox, "atspi", el.label or el.role, conf, element=el,
                  note=f"{el.role} '{el.label}'" + (" (ambiguous)" if best - runner < 3 else ""))


async def locate_ocr(description: str, img: Image.Image) -> Target | None:
    ok, _ = screen.ocr_available()
    if not ok:
        return None
    text = _quoted_or_core(description)
    words = await asyncio.to_thread(screen.ocr_words, img)
    if not words:
        return None
    hits = screen.ocr_find(words, text)
    if not hits or hits[0][0] < float(_cfg("perception.locate.ocr_min_score", 80)):
        return None
    score, ib, found = hits[0]
    smap = get_map(img)
    lb = smap.bbox_to_logical(ib)
    cx, cy = smap.to_logical(ib[0] + ib[2] / 2, ib[1] + ib[3] / 2)
    return Target(cx, cy, lb, "ocr", found, min(1.0, score / 100) * 0.9)


_FILLER = {"the", "a", "an", "button", "link", "field", "icon", "tab", "menu", "item", "click", "on", "press", "box", "labeled", "labelled", "called", "named", "that", "says"}


def _quoted_or_core(description: str) -> str:
    m = re.search(r"['\"“‘]([^'\"”’]+)['\"”’]", description)
    if m:
        return m.group(1)
    words = [w for w in description.split() if w.lower() not in _FILLER]
    return " ".join(words) or description


MARKS_PROMPT = (
    "This screenshot has numbered boxes drawn over UI elements.\n"
    "Which numbered box is: {desc}\n"
    "{legend}"
    "Answer with ONLY the number of the best box, or `none` if no box matches."
)

COORDS_PROMPT = (
    "Find this UI element in the screenshot: {desc}\n"
    "Reply with ONLY JSON: {{\"point\": [x, y]}} where x and y are the element's centre "
    "on a 0-1000 scale (0,0 = top-left, 1000,1000 = bottom-right). "
    "If it is not visible reply {{\"point\": null}}."
)


async def locate_marks(description: str, img: Image.Image, elements: list[Any] | None = None, ctx: Any = None) -> Target | None:
    from incanta.perception import marks

    ms = await asyncio.to_thread(marks.build_marks, img, elements)
    if not ms.marks:
        return None
    if ctx is not None:
        marks.store(ctx, ms)
    legend = ms.legend(60)
    prompt = MARKS_PROMPT.format(desc=description, legend=("Known labels:\n" + legend + "\n") if any(m.label for m in ms.marks.values()) else "")
    reply, _ = await _ask_vision(prompt, ms.image, max_tokens=20)
    n = parse_mark_reply(reply, set(ms.marks))
    if n is None:
        return None
    m = ms.marks[n]
    return Target(m.x, m.y, m.bbox, "marks", m.label or f"mark {n}", 0.7, mark=n, note=f"model said {reply[:30]!r}")


async def locate_coords(description: str, img: Image.Image) -> Target | None:
    reply, f = await _ask_vision(COORDS_PROMPT.format(desc=description), img, max_tokens=60)
    if re.search(r"null|none|not visible", reply, re.I) and not re.search(r"\d", reply):
        return None
    W, H = round(img.width * f), round(img.height * f)
    parsed = parse_coords_reply(reply, W, H, _cfg("perception.vision.coords", "auto"))
    if parsed is None:
        return None
    px, py, pb = parsed
    smap: ScreenMap = get_map(img).scaled(f)
    x, y = smap.to_logical(px, py)
    lb = smap.bbox_to_logical(pb) if pb else None
    return Target(x, y, lb, "coords", description, 0.5, note=f"model said {reply[:40]!r}")


async def locate(description: str, ctx: Any = None, *, role: str | None = None, app: str | None = None,
                 allow_vision: bool | None = None) -> Target:
    """Find ``description`` on screen. Raises ``NotFound`` with the reasons tried."""
    from incanta.perception import atspi

    tried: list[str] = []
    elements: list[Any] = []
    try:
        snap = await asyncio.to_thread(atspi.snapshot_full, app)
        elements = snap.elements if snap.ok else []
        if not snap.ok:
            tried.append(f"a11y: {snap.error}")
    except Exception as e:  # noqa: BLE001
        tried.append(f"a11y: {e}")
    t = await locate_atspi(description, role=role, elements=elements) if elements else None
    if t:
        return t
    if elements:
        tried.append("a11y: no confident match")

    try:
        img, _ = await asyncio.to_thread(capture_scope, None)
    except Exception as e:  # noqa: BLE001
        raise NotFound("; ".join(tried + [f"screenshot failed: {e}"])) from e

    ok, why = screen.ocr_available()
    if ok:
        t = await locate_ocr(description, img)
        if t:
            return t
        tried.append("ocr: no match")
    else:
        tried.append("ocr: unavailable")

    if allow_vision is None:
        allow_vision = vision_enabled()
    if allow_vision:
        try:
            t = await locate_marks(description, img, elements, ctx)
            if t:
                return t
            tried.append("marks: model found none")
            t = await locate_coords(description, img)
            if t:
                return t
            tried.append("coords: model found none")
        except Exception as e:  # noqa: BLE001
            log.warning("vision grounding failed: %s", e)
            tried.append(f"vision: {type(e).__name__}: {e}")
    raise NotFound(f"couldn't find {description!r} ({'; '.join(tried)})")


DESCRIBE_SYSTEM = (
    "You are the eyes of a Linux desktop voice assistant. Answer about the screenshot "
    "concisely (2-4 sentences, spoken aloud). Quote exact on-screen text when it matters "
    "(error messages, names, numbers). If asked what an error means, explain it and suggest a fix."
)


async def describe(question: str | None = None, ctx: Any = None, *, scope: str = "screen", img: Image.Image | None = None) -> str:
    """Ask the vision model about the screen ("what's on my screen", "what does this error mean")."""
    if img is None:
        img, _ = await asyncio.to_thread(capture_scope, scope)
    q = question or "Briefly describe what is on the screen and what the user is doing."
    extra = ""
    ok, _ = screen.ocr_available()
    if ok:
        txt = await asyncio.to_thread(screen.ocr, img)
        if txt:
            extra = "\n\nOCR text (may contain errors):\n" + txt[:3000]
    reply, _ = await _ask_vision(q + extra, img, system=DESCRIBE_SYSTEM, max_tokens=400)
    return reply
