"""Voice activity detection and endpointing.

* ``SileroVAD``: the official Silero VAD ONNX model (v5/v6 interface) on
  onnxruntime, ~0.2 ms per 32 ms frame on CPU. Downloaded on first use into
  ``cache_dir/models`` and verified (structure, a test inference, and an
  optional pinned sha256).
* ``EnergyVAD``: adaptive-noise-floor energy detector. Always available; the
  fallback when onnxruntime or the model is missing.
* ``Endpointer``: turns per-frame speech probabilities into utterances, with
  hysteresis, a minimum speech length, tunable trailing silence and pre-roll.

Config:
    voice.vad.engine        = "silero"   # silero | energy
    voice.vad.threshold     = 0.5
    voice.vad.silence_ms    = 500        # trailing silence that ends an utterance
    voice.vad.min_speech_ms = 200
    voice.vad.max_speech_s  = 30
    voice.vad.model_sha256  = ""         # pin a specific silero_vad.onnx
"""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

import numpy as np

from incanta.voice.audio import FRAME_SAMPLES, SAMPLE_RATE, rms

log = logging.getLogger("incanta.voice.vad")

SILERO_URL = "https://github.com/snakers4/silero-vad/raw/master/src/silero_vad/data/silero_vad.onnx"
SILERO_KNOWN_SHA256 = {
    "f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31",
}
_CONTEXT = 64  # samples of the previous frame Silero v5+ expects in front of each frame


class VAD(Protocol):
    name: str

    def prob(self, frame: np.ndarray) -> float: ...
    def reset(self) -> None: ...


# ------------------------------------------------------------------ silero
class SileroVAD:
    name = "silero"

    def __init__(self, model_path: str) -> None:
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        opts.log_severity_level = 3
        self._sess = ort.InferenceSession(model_path, sess_options=opts, providers=["CPUExecutionProvider"])
        names = {i.name for i in self._sess.get_inputs()}
        if not {"input", "state", "sr"} <= names:
            raise RuntimeError(f"unexpected Silero VAD inputs {sorted(names)} (need v5 or newer)")
        self._sr = np.array(SAMPLE_RATE, dtype=np.int64)
        self.reset()

    def reset(self) -> None:
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros(_CONTEXT, dtype=np.float32)
        self._pending = np.zeros(0, dtype=np.float32)
        self._last = 0.0

    def _infer(self, chunk: np.ndarray) -> float:
        x = np.concatenate([self._context, chunk])[np.newaxis, :].astype(np.float32)
        out, self._state = self._sess.run(None, {"input": x, "state": self._state, "sr": self._sr})
        self._context = chunk[-_CONTEXT:].copy()
        return float(out.reshape(-1)[0])

    def prob(self, frame: np.ndarray) -> float:
        """Speech probability for a frame of any length (processed in 512-sample steps)."""
        data = np.concatenate([self._pending, np.asarray(frame, dtype=np.float32).reshape(-1)])
        n = data.size // FRAME_SAMPLES
        probs = [self._infer(data[i * FRAME_SAMPLES:(i + 1) * FRAME_SAMPLES]) for i in range(n)]
        self._pending = data[n * FRAME_SAMPLES:]
        if probs:
            self._last = max(probs)
        return self._last


def ensure_silero_model() -> str:
    from incanta.config import get_config
    from incanta.voice.models import ensure_file, sha256_of

    pinned = str(get_config().get("voice.vad.model_sha256", "") or "") or None
    path = ensure_file("silero_vad.onnx", SILERO_URL, min_bytes=1_000_000, sha256=pinned)
    if not pinned and sha256_of(path) not in SILERO_KNOWN_SHA256:
        log.info("silero_vad.onnx is a newer upstream build; verifying by inference")
    _verify_silero(str(path))
    return str(path)


def _verify_silero(path: str) -> None:
    vad = SileroVAD(path)
    p = vad.prob(np.zeros(FRAME_SAMPLES * 4, dtype=np.float32))
    if not (0.0 <= p <= 1.0) or p > 0.5:
        raise RuntimeError(f"silero_vad.onnx failed verification (silence prob {p:.2f})")


# ------------------------------------------------------------------ energy
class EnergyVAD:
    """Energy detector with an adaptive noise floor. Returns a pseudo-probability."""

    name = "energy"

    def __init__(self, margin_db: float = 12.0, floor_db: float = -60.0) -> None:
        self.margin_db = margin_db
        self.initial_floor = floor_db
        self.reset()

    def reset(self) -> None:
        self.floor_db = self.initial_floor

    def prob(self, frame: np.ndarray) -> float:
        db = 20.0 * math.log10(rms(np.asarray(frame)) + 1e-9)
        # Floor follows quiet frames quickly and loud frames very slowly.
        rate = 0.2 if db < self.floor_db else 0.002
        self.floor_db += rate * (db - self.floor_db)
        x = (db - self.floor_db - self.margin_db) / 3.0
        return float(1.0 / (1.0 + math.exp(-x)))


def get_vad(engine: str | None = None) -> VAD:
    """Silero if possible, else energy."""
    from incanta.config import get_config

    engine = (engine or get_config().get("voice.vad.engine", "silero")).lower()
    if engine == "silero":
        try:
            return SileroVAD(ensure_silero_model())
        except Exception as exc:  # noqa: BLE001
            log.warning("Silero VAD unavailable (%s); using energy VAD", exc)
    return EnergyVAD()


# --------------------------------------------------------------- endpointer
class EndKind(Enum):
    START = "start"
    END = "end"


@dataclass
class EndpointEvent:
    kind: EndKind
    audio: np.ndarray | None = None  # set on END: the whole utterance incl. pre-roll

    @property
    def duration(self) -> float:
        return 0.0 if self.audio is None else self.audio.size / SAMPLE_RATE


@dataclass
class EndpointConfig:
    threshold: float = 0.5
    neg_threshold: float | None = None  # default threshold - 0.15
    min_speech_ms: int = 200
    silence_ms: int = 500
    preroll_ms: int = 300
    max_speech_s: float = 30.0

    @classmethod
    def from_config(cls, **overrides: float) -> "EndpointConfig":
        from incanta.config import get_config

        cfg = get_config()
        base = cls(
            threshold=float(cfg.get("voice.vad.threshold", 0.5)),
            min_speech_ms=int(cfg.get("voice.vad.min_speech_ms", 200)),
            silence_ms=int(cfg.get("voice.vad.silence_ms", 500)),
            preroll_ms=int(cfg.get("voice.audio.preroll_ms", 300)),
            max_speech_s=float(cfg.get("voice.vad.max_speech_s", 30)),
        )
        for k, v in overrides.items():
            setattr(base, k, v)
        return base


class Endpointer:
    """Frame-by-frame utterance segmentation.

    ``feed(frame, prob)`` returns an ``EndpointEvent`` when speech starts
    (after ``min_speech_ms`` of speech) and when it ends (after ``silence_ms``
    below ``neg_threshold``, or at ``max_speech_s``).
    """

    def __init__(self, cfg: EndpointConfig | None = None) -> None:
        self.cfg = cfg or EndpointConfig()
        self.reset()

    @property
    def neg_threshold(self) -> float:
        c = self.cfg
        return c.neg_threshold if c.neg_threshold is not None else max(0.05, c.threshold - 0.15)

    def reset(self) -> None:
        self.in_speech = False
        self._pre: deque[np.ndarray] = deque()
        self._pre_len = 0
        self._frames: list[np.ndarray] = []
        self._speech_samples = 0  # consecutive speech before START
        self._silence_samples = 0
        self._total = 0

    def seed(self, audio: np.ndarray, *, in_speech: bool = False) -> None:
        """Pre-load audio: as pre-roll, or (``in_speech``) as an utterance already under way
        (after a barge-in the user is mid-sentence)."""
        audio = np.asarray(audio, dtype=np.float32).reshape(-1)
        if not audio.size:
            return
        if in_speech:
            self.in_speech = True
            self._frames = [audio]
            self._total = audio.size
            self._silence_samples = 0
        else:
            self._push_pre(audio)

    def _push_pre(self, frame: np.ndarray) -> None:
        limit = SAMPLE_RATE * self.cfg.preroll_ms // 1000
        self._pre.append(frame)
        self._pre_len += frame.size
        while self._pre and self._pre_len - self._pre[0].size >= limit:
            self._pre_len -= self._pre.popleft().size

    def feed(self, frame: np.ndarray, prob: float) -> EndpointEvent | None:
        c = self.cfg
        if not self.in_speech:
            self._push_pre(frame)
            if prob >= c.threshold:
                self._speech_samples += frame.size
                if self._speech_samples * 1000 >= c.min_speech_ms * SAMPLE_RATE:
                    self.in_speech = True
                    self._frames = list(self._pre)
                    self._total = sum(f.size for f in self._frames)
                    self._pre.clear()
                    self._pre_len = 0
                    self._silence_samples = 0
                    return EndpointEvent(EndKind.START)
            elif prob < self.neg_threshold:
                self._speech_samples = 0
            return None

        self._frames.append(frame)
        self._total += frame.size
        if prob < self.neg_threshold:
            self._silence_samples += frame.size
        elif prob >= c.threshold:
            self._silence_samples = 0
        ended = self._silence_samples * 1000 >= c.silence_ms * SAMPLE_RATE
        if ended or self._total >= c.max_speech_s * SAMPLE_RATE:
            return self.flush()
        return None

    def flush(self) -> EndpointEvent | None:
        """End the current utterance now (push-to-talk release). None if no speech."""
        if not self.in_speech:
            self.reset()
            return None
        # Trim most of the trailing silence; keep 150 ms so words aren't clipped.
        audio = self.snapshot()
        if audio is None:
            audio = np.zeros(0, np.float32)
        self.reset()
        return EndpointEvent(EndKind.END, audio)

    @property
    def trailing_silence_ms(self) -> float:
        """How long the current utterance has been below the end threshold."""
        return self._silence_samples * 1000 / SAMPLE_RATE

    def snapshot(self) -> np.ndarray | None:
        """The utterance so far, trimmed like ``flush`` would trim it, without ending it.

        Early transcription works on this copy while the hangover is still
        running; None before speech has started."""
        if not self.in_speech or not self._frames:
            return None
        audio = np.concatenate(self._frames)
        keep = SAMPLE_RATE * 150 // 1000
        cut = max(0, self._silence_samples - keep)
        if cut and cut < audio.size:
            audio = audio[: audio.size - cut]
        return audio

    def take_all(self) -> np.ndarray:
        """Everything buffered (pre-roll + speech), for push-to-talk release."""
        frames = list(self._pre) + self._frames if not self.in_speech else self._frames
        audio = np.concatenate(frames) if frames else np.zeros(0, np.float32)
        self.reset()
        return audio
