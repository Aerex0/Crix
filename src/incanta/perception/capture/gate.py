"""Change gate: decide on the machine, from tiny grey thumbnails, whether the
screen changed enough to be worth a new frame.

Each thumbnail is split into square cells. Two comparisons run per tick:

* against the previous tick, per cell, to learn which areas keep moving on
  their own (a playing video, a spinner, a blinking caret, a clock). A cell
  that moved in half of the recent ticks is "busy" and is ignored, and its
  baseline just follows along, so the end of a video does not read as a
  change either;
* against the baseline (the thumbnail of the last change), over the still
  cells. A change is reported when the mean absolute difference over those
  cells passes ``threshold`` (big, soft changes: a theme switch, a fade), or
  any one thumbnail pixel in a still cell differs by more than
  ``cell_threshold`` (small, sharp changes: one typed character, a checkbox,
  a tooltip, which a mean over a 1080p screen would average away).

Screen pixels are exact (no sensor noise, no compression before the gate), so
an unchanged screen gives a difference of exactly zero and the pixel test
can be strict without false alarms.

Because the baseline only moves on a change, slow drift below the threshold
adds up and is eventually reported instead of being lost. A heartbeat is
reported every ``heartbeat`` seconds without a change, so the newest frame is
never older than that.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

import numpy as np


@dataclass
class GateConfig:
    threshold: float = 1.0        # mean abs grey diff (0-255) over the still cells
    cell_threshold: float = 24.0  # one thumbnail pixel this different, in a still cell, is a change
    cell: int = 16                # cell side, thumbnail pixels
    motion: float = 12.0          # pixel diff between ticks that marks a cell as "moved"
    busy_window: int = 8          # ticks of motion history per cell
    busy_ticks: int = 4           # moved in this many of them -> busy, ignored
    heartbeat: float = 2.0        # seconds

    @classmethod
    def from_config(cls, get: Callable[[str, Any], Any]) -> "GateConfig":
        d = cls()
        return cls(
            threshold=float(get("capture.threshold", d.threshold)),
            cell_threshold=float(get("capture.cell_threshold", d.cell_threshold)),
            cell=int(get("capture.cell", d.cell)),
            motion=float(get("capture.motion", d.motion)),
            busy_window=int(get("capture.busy_window", d.busy_window)),
            busy_ticks=int(get("capture.busy_ticks", d.busy_ticks)),
            heartbeat=float(get("capture.heartbeat", d.heartbeat)),
        )


@dataclass
class Decision:
    kind: str | None              # "first" | "change" | "heartbeat" | None (nothing to report)
    score: float = 0.0            # mean diff over still cells vs. the baseline
    peak: float = 0.0             # largest still-pixel diff
    box: tuple[int, int, int, int] | None = None   # changed area, thumbnail px (x, y, w, h)
    busy: int = 0                 # number of cells currently ignored
    drift: float = 0.0            # diff vs. the baseline even when below the threshold


def _cell_edges(shape: tuple[int, ...], cell: int) -> tuple[np.ndarray, np.ndarray]:
    return np.arange(0, shape[0], cell), np.arange(0, shape[1], cell)


def cell_max(diff: np.ndarray, cell: int) -> np.ndarray:
    """Largest value of ``diff`` in each ``cell`` x ``cell`` block."""
    rows, cols = _cell_edges(diff.shape, cell)
    return np.maximum.reduceat(np.maximum.reduceat(diff, rows, axis=0), cols, axis=1)


def cell_means(diff: np.ndarray, cell: int) -> np.ndarray:
    """Mean of ``diff`` over ``cell`` x ``cell`` blocks; edge blocks may be smaller."""
    h, w = diff.shape
    rows = np.arange(0, h, cell)
    cols = np.arange(0, w, cell)
    sums = np.add.reduceat(np.add.reduceat(diff, rows, axis=0), cols, axis=1)
    counts = np.outer(np.diff(np.append(rows, h)), np.diff(np.append(cols, w)))
    return sums / counts


@dataclass
class ChangeGate:
    cfg: GateConfig = field(default_factory=GateConfig)
    baseline: np.ndarray | None = None
    prev: np.ndarray | None = None
    last_emit: float = float("-inf")
    _history: deque[np.ndarray] = field(default_factory=deque)

    def reset(self) -> None:
        self.baseline = self.prev = None
        self.last_emit = float("-inf")
        self._history.clear()

    def busy_mask(self) -> np.ndarray | None:
        if not self._history:
            return None
        return np.sum(np.stack(self._history), axis=0) >= self.cfg.busy_ticks

    def feed(self, grey: np.ndarray, t: float) -> Decision:
        """Process one thumbnail captured at monotonic time ``t``."""
        cur = grey.astype(np.int16)
        if self.baseline is None or self.baseline.shape != cur.shape:
            self.reset()
            self.baseline = self.prev = cur
            self.last_emit = t
            return Decision("first")

        assert self.prev is not None
        moved = cell_max(np.abs(cur - self.prev), self.cfg.cell) > self.cfg.motion
        self._history.append(moved)
        while len(self._history) > self.cfg.busy_window:
            self._history.popleft()
        self.prev = cur

        busy = self.busy_mask()
        assert busy is not None
        if busy.any():
            # Busy areas follow along so they never count, now or when they stop.
            pix = np.kron(busy, np.ones((self.cfg.cell, self.cfg.cell), dtype=bool))[: cur.shape[0], : cur.shape[1]]
            self.baseline = np.where(pix, cur, self.baseline)

        diff = np.abs(cur - self.baseline)
        means, peaks = cell_means(diff, self.cfg.cell), cell_max(diff, self.cfg.cell)
        still = ~busy
        if not still.any():
            return self._idle(t, Decision(None, busy=int(busy.sum())))
        score = float(means[still].mean())
        peak = float(peaks[still].max())
        if score > self.cfg.threshold or peak > self.cfg.cell_threshold:
            hit = ((peaks > self.cfg.motion) | (means > self.cfg.threshold)) & still
            self.baseline = cur
            self.last_emit = t
            return Decision("change", score, peak, self._box(hit), int(busy.sum()), score)
        return self._idle(t, Decision(None, score, peak, None, int(busy.sum()), score))

    def tick(self, t: float) -> Decision:
        """No new pixels this tick (the stream only sends frames on damage)."""
        if self.baseline is None:
            return Decision(None)
        if self._history:
            self._history.append(np.zeros_like(self._history[-1]))
            while len(self._history) > self.cfg.busy_window:
                self._history.popleft()
        return self._idle(t, Decision(None))

    def _idle(self, t: float, d: Decision) -> Decision:
        if t - self.last_emit >= self.cfg.heartbeat:
            self.last_emit = t
            d.kind = "heartbeat"
        return d

    def _box(self, hit: np.ndarray) -> tuple[int, int, int, int] | None:
        if not hit.any():
            return None
        ys, xs = np.nonzero(hit)
        c = self.cfg.cell
        x0, y0 = int(xs.min()) * c, int(ys.min()) * c
        x1, y1 = (int(xs.max()) + 1) * c, (int(ys.max()) + 1) * c
        assert self.baseline is not None
        h, w = self.baseline.shape
        return (x0, y0, min(x1, w) - x0, min(y1, h) - y0)
