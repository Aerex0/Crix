"""Barge-in: deciding that the *user* (not Incanta's own voice) is talking.

Without hardware echo cancellation the mic hears the speakers. ``EchoGuard``
learns the speaker→mic coupling while Incanta talks (the ratio of mic level to
playback level, low percentile) and only accepts frames clearly louder than
the expected echo. With headphones, or PipeWire's echo-cancel source, the
coupling is ~0 and any speech barges in.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

import numpy as np

from incanta.voice.audio import SAMPLE_RATE, rms


class EchoGuard:
    def __init__(self, margin: float = 2.5, history: int = 120, min_play_level: float = 1e-3) -> None:
        self.margin = margin
        self.min_play_level = min_play_level
        self._ratios: deque[float] = deque(maxlen=history)

    def reset(self) -> None:
        self._ratios.clear()

    @property
    def coupling(self) -> float:
        if len(self._ratios) < 8:
            return 1.0  # unknown yet: assume loud speakers next to the mic
        return float(np.percentile(np.fromiter(self._ratios, float), 30))

    def is_user(self, mic_level: float, play_level: float) -> bool:
        if play_level < self.min_play_level:
            return True
        ratio = mic_level / play_level
        user = ratio > self.coupling * self.margin
        if not user:
            self._ratios.append(ratio)
        return user


@dataclass
class BargeInDetector:
    """Fires once the user has spoken over Incanta for ``min_ms``."""

    threshold: float = 0.7
    min_ms: int = 280
    margin: float = 2.5

    def __post_init__(self) -> None:
        self.guard = EchoGuard(self.margin)
        self.reset()

    def reset(self) -> None:
        self._speech = 0
        self._frames: list[np.ndarray] = []

    def new_playback(self) -> None:
        """Keep the coupling estimate across sentences, but clear partial speech."""
        self.reset()

    @property
    def audio(self) -> np.ndarray:
        """The frames that triggered the barge-in (seed for the next utterance)."""
        return np.concatenate(self._frames) if self._frames else np.zeros(0, np.float32)

    def feed(self, frame: np.ndarray, prob: float, play_level: float) -> bool:
        if prob >= self.threshold and self.guard.is_user(rms(frame), play_level):
            self._speech += frame.size
            self._frames.append(frame)
        else:
            # Tolerate one short dip, otherwise start over.
            self._speech = max(0, self._speech - frame.size * 2)
            if self._speech == 0:
                self._frames.clear()
            else:
                self._frames.append(frame)
        return self._speech * 1000 >= self.min_ms * SAMPLE_RATE
