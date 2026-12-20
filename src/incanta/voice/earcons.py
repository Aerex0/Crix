"""Soft earcons generated with numpy (no sound files).

``earcon("wake" | "done" | "error" | "listen" | "stop")`` returns ``(audio, rate)``.
Config: ``voice.earcons.enabled`` (true), ``voice.earcons.volume`` (0.25).
"""

from __future__ import annotations

from functools import lru_cache

import numpy as np

RATE = 24000

# (frequency Hz, start s, duration s) per note
_SHAPES: dict[str, list[tuple[float, float, float]]] = {
    "wake": [(660.0, 0.0, 0.09), (990.0, 0.07, 0.14)],     # rising fifth: "I'm listening"
    "listen": [(880.0, 0.0, 0.08)],                          # single soft blip (follow-up)
    "done": [(880.0, 0.0, 0.08), (660.0, 0.06, 0.12)],     # falling: finished
    "stop": [(520.0, 0.0, 0.10)],                            # barge-in / cancelled
    "error": [(330.0, 0.0, 0.12), (262.0, 0.13, 0.18)],    # low, two notes
}


def _note(freq: float, dur: float, rate: int) -> np.ndarray:
    t = np.arange(int(dur * rate)) / rate
    # Sine plus a little 2nd harmonic for warmth; exponential decay; 5 ms attack.
    tone = np.sin(2 * np.pi * freq * t) + 0.25 * np.sin(4 * np.pi * freq * t)
    env = np.exp(-t * 5.0 / max(dur, 1e-3))
    attack = np.minimum(1.0, t / 0.005)
    return (tone * env * attack).astype(np.float32)


@lru_cache(maxsize=32)
def _render(name: str, volume: float, rate: int) -> np.ndarray:
    notes = _SHAPES.get(name, _SHAPES["done"])
    total = max(start + dur for _, start, dur in notes) + 0.02
    out = np.zeros(int(total * rate), dtype=np.float32)
    for freq, start, dur in notes:
        n = _note(freq, dur, rate)
        i = int(start * rate)
        out[i:i + n.size] += n
    peak = float(np.max(np.abs(out))) or 1.0
    return (out / peak * volume).astype(np.float32)


def earcon(name: str, volume: float | None = None, rate: int = RATE) -> tuple[np.ndarray, int]:
    if volume is None:
        from incanta.config import get_config

        volume = float(get_config().get("voice.earcons.volume", 0.25))
    return _render(name, round(float(volume), 3), rate).copy(), rate
