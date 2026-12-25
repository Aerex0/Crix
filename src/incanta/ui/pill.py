"""Pill model: where the floating pill sits, what it says, and when text becomes a card.

No GUI imports, so the overlay (system Python + GTK) and the tests can both use it.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, replace
from pathlib import Path

LABELS = {
    "idle": "",
    "listening": "Listening",
    "thinking": "Thinking",
    "acting": "Working",
    "speaking": "Speaking",
    "error": "Something went wrong",
    "offline": "Offline",
}
SHORT_REPLY_CHARS = 90
TOP_GAP = 10


def label_for(state: str) -> str:
    return LABELS.get(state, "")


def is_busy(state: str) -> bool:
    return state not in ("idle", "offline")


def fits_in_pill(text: str) -> bool:
    text = text.strip()
    return len(text) <= SHORT_REPLY_CHARS and "\n" not in text


@dataclass(frozen=True)
class Placement:
    """The pill's top-centre point, so it stays centred as it grows and shrinks."""

    center_x: float
    top: float
    monitor: str = ""

    def moved(self, dx: float, dy: float) -> Placement:
        return replace(self, center_x=self.center_x + dx, top=self.top + dy)

    def on_monitor(self, monitor: str) -> Placement:
        return replace(self, monitor=monitor)

    def margins(self, width: int, height: int, screen_w: int, screen_h: int) -> tuple[int, int]:
        left = round(self.center_x - width / 2)
        left = max(0, min(left, screen_w - width))
        top = max(0, min(round(self.top), screen_h - height))
        return left, top


def default_placement(screen_w: int) -> Placement:
    return Placement(screen_w / 2, TOP_GAP)


def state_file() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "incanta" / "pill.json"


def load_placement(screen_w: int, path: Path | None = None) -> Placement:
    path = path or state_file()
    try:
        data = json.loads(path.read_text())
        return Placement(float(data["center_x"]), float(data["top"]), str(data.get("monitor", "")))
    except (OSError, ValueError, KeyError, TypeError):
        return default_placement(screen_w)


def save_placement(placement: Placement, path: Path | None = None) -> None:
    path = path or state_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"center_x": placement.center_x, "top": placement.top, "monitor": placement.monitor}))


def pick_monitor(saved: str, available: list[str]) -> int:
    """Index of the saved monitor if it is connected, else the first one."""
    return available.index(saved) if saved in available else 0
