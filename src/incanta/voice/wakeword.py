"""Wake word engines.

All engines share one tiny interface, fed by the runtime's single mic loop:

    hit = engine.process(frame, speech_prob)   # cheap; heavy work runs in a worker thread
    if hit: ...                                # WakeHit(name, confidence, remainder, audio)

Engines (``voice.wakeword.engine``):
  * ``auto``       : ``livekit`` if a hey_incanta.onnx model is found, else ``transcript``.
  * ``livekit``    : livekit-wakeword ONNX classifier (local; no LiveKit server).
                     Train one with ``uv run livekit-wakeword run configs/hey_incanta.yaml``.
  * ``transcript`` : a tiny Whisper transcribes each short speech segment and
                     fuzzy-matches "hey incanta" / "incanta". Works out of the box, and
                     "hey incanta, open firefox" in one breath runs straight away.
  * ``none``       : no wake word; push-to-talk (``incanta ptt``) or always-listening.

Config:
    voice.wakeword.engine           = "auto"
    voice.wakeword.model            = ""        # path to a livekit-wakeword .onnx
    voice.wakeword.threshold        = 0.5
    voice.wakeword.debounce_s       = 2.0
    voice.wakeword.phrases          = ["incanta"]  # transcript engine: names to match
    voice.wakeword.transcript_model = "tiny.en"
"""

from __future__ import annotations

import concurrent.futures
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol

import numpy as np

from incanta.voice.audio import SAMPLE_RATE
from incanta.voice.vad import EndKind, EndpointConfig, Endpointer

log = logging.getLogger("incanta.voice.wakeword")


@dataclass
class WakeHit:
    name: str
    confidence: float
    remainder: str = ""                       # words after the wake phrase ("open firefox")
    audio: np.ndarray | None = field(default=None, repr=False)  # the segment (transcript engine)


class WakeEngine(Protocol):
    name: str

    def process(self, frame: np.ndarray, prob: float) -> WakeHit | None: ...
    def reset(self) -> None: ...
    def close(self) -> None: ...


class _Worker:
    """One background thread; at most one job in flight, results polled per frame."""

    def __init__(self, name: str) -> None:
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix=name)
        self._job: concurrent.futures.Future | None = None

    @property
    def busy(self) -> bool:
        return self._job is not None and not self._job.done()

    def submit(self, fn: Callable, *args: object) -> bool:
        if self.busy:
            return False
        self._job = self._pool.submit(fn, *args)
        return True

    def poll(self) -> object | None:
        job = self._job
        if job is None or not job.done():
            return None
        self._job = None
        try:
            return job.result()
        except Exception:  # noqa: BLE001
            log.warning("wake word worker failed", exc_info=True)
            return None

    def cancel(self) -> None:
        if self._job is not None:
            self._job.cancel()
            self._job = None

    def close(self) -> None:
        self.cancel()
        self._pool.shutdown(wait=False, cancel_futures=True)


# -------------------------------------------------------------------- none
class NoWake:
    name = "none"

    def process(self, frame: np.ndarray, prob: float) -> WakeHit | None:
        return None

    def reset(self) -> None: ...

    def close(self) -> None: ...


# ----------------------------------------------------------------- livekit
class LiveKitWake:
    """livekit-wakeword classifier over a sliding 2 s window, run every ``hop_ms``.

    Inference is skipped while the window holds no speech (VAD-gated), so the
    idle CPU cost is close to zero.
    """

    name = "livekit"
    WINDOW = 2 * SAMPLE_RATE

    def __init__(self, model_path: str, threshold: float = 0.5, debounce_s: float = 2.0, hop_ms: int = 160,
                 gate: float = 0.25) -> None:
        from livekit.wakeword import WakeWordModel

        self.model = WakeWordModel(models=[model_path])
        self.label = Path(model_path).stem
        self.threshold, self.debounce_s, self.gate = threshold, debounce_s, gate
        self.hop = SAMPLE_RATE * hop_ms // 1000
        self._worker = _Worker("incanta-wake")
        self._last_hit = 0.0
        self.reset()

    def reset(self) -> None:
        self._buf = np.zeros(self.WINDOW, dtype=np.float32)
        self._since_hop = 0
        self._speech_age = 10**9  # samples since the last speechy frame
        self._worker.cancel()

    def process(self, frame: np.ndarray, prob: float) -> WakeHit | None:
        n = frame.size
        self._buf = np.concatenate([self._buf[n:], frame]) if n < self.WINDOW else frame[-self.WINDOW:].copy()
        self._since_hop += n
        self._speech_age = 0 if prob >= self.gate else self._speech_age + n

        scores = self._worker.poll()
        if isinstance(scores, dict) and scores:
            name, score = max(scores.items(), key=lambda kv: kv[1])
            now = time.monotonic()
            if score >= self.threshold and now - self._last_hit >= self.debounce_s:
                self._last_hit = now
                self._buf[:] = 0.0
                return WakeHit(name, float(score))

        if self._since_hop >= self.hop and self._speech_age < self.WINDOW:
            if self._worker.submit(self.model.predict, self._buf.copy()):
                self._since_hop = 0
        return None

    def close(self) -> None:
        self._worker.close()


# -------------------------------------------------------------- transcript
_FILLERS = {"hey", "hi", "hello", "ok", "okay", "yo", "oh", "a", "um", "uh", "so", "and"}
_ALIASES = {"incanta", "encanta", "incanto", "encanto", "incanter", "incantor", "inkanta",
            "incantra", "incantar", "incantah", "encantah", "incantia"}


_SPLIT_PREFIXES = {"in", "en", "an", "inn", "ink", "un"}


def _phonetic(word: str) -> str:
    w = re.sub(r"[^a-z]", "", word.lower()).replace("c", "k").replace("y", "i")
    w = re.sub(r"(.)\1+", r"\1", w)
    return w.replace("ks", "x")


def match_wake(text: str, phrases: list[str] | None = None, *, min_ratio: float = 80.0) -> tuple[bool, str]:
    """Does ``text`` start with the wake word? Returns (matched, remainder).

    The name must be among the first words, after fillers like "hey"/"okay".
    """
    from rapidfuzz import fuzz

    names = [p.lower().split()[-1] for p in (phrases or ["incanta"]) if p.strip()]
    targets = {_phonetic(n) for n in names} | ({_phonetic(a) for a in _ALIASES} if "incanta" in names else set())
    words = text.split()

    def hit(ph: str) -> bool:
        return ph in targets or any(len(ph) >= 3 and fuzz.ratio(ph, t) >= min_ratio for t in targets)

    for i, raw in enumerate(words[:4]):
        tok = re.sub(r"[^\w']", "", raw.lower())
        if not tok:
            continue
        if hit(_phonetic(tok)):
            return True, " ".join(words[i + 1:]).lstrip(" ,.!?;:-").strip()
        # Whisper often splits the name: "in canta", "en canta".
        if tok in _SPLIT_PREFIXES and i + 1 < len(words):
            nxt = re.sub(r"[^\w']", "", words[i + 1].lower())
            if nxt and hit(_phonetic(tok + nxt)):
                return True, " ".join(words[i + 2:]).lstrip(" ,.!?;:-").strip()
        if tok not in _FILLERS:
            return False, ""
    return False, ""


class TranscriptWake:
    """Wake word by transcription: tiny Whisper on each short speech segment."""

    name = "transcript"

    def __init__(self, transcribe: Callable[[np.ndarray], str], phrases: list[str] | None = None,
                 max_segment_s: float = 8.0) -> None:
        self.transcribe = transcribe
        self.phrases = phrases or ["incanta"]
        self.endpointer = Endpointer(EndpointConfig(min_speech_ms=150, silence_ms=350, preroll_ms=250,
                                                    max_speech_s=max_segment_s))
        self._worker = _Worker("incanta-wake-stt")

    def reset(self) -> None:
        self.endpointer.reset()
        self._worker.cancel()

    def _check(self, audio: np.ndarray) -> WakeHit | None:
        text = self.transcribe(audio)
        ok, rest = match_wake(text, self.phrases)
        log.debug("wake transcript %r -> %s", text, ok)
        return WakeHit("incanta", 0.9, rest, audio) if ok else None

    def process(self, frame: np.ndarray, prob: float) -> WakeHit | None:
        hit = self._worker.poll()
        ev = self.endpointer.feed(frame, prob)
        if ev is not None and ev.kind is EndKind.END and ev.audio is not None:
            if not self._worker.submit(self._check, ev.audio):
                log.debug("wake check busy; dropped a segment")
        return hit if isinstance(hit, WakeHit) else None

    def close(self) -> None:
        self._worker.close()


# ----------------------------------------------------------------- factory
def find_wake_model(configured: str = "") -> Path | None:
    from incanta.config import get_config

    if configured:
        p = Path(configured).expanduser()
        return p if p.exists() else None
    root = Path(__file__).resolve().parents[3]
    for base in (get_config().data_dir / "models", Path.cwd() / "models", root / "models"):
        p = base / "hey_incanta.onnx"
        if p.exists():
            return p
    return None


def get_wake_engine(engine: str | None = None, *, transcribe: Callable[[np.ndarray], str] | None = None) -> WakeEngine:
    from incanta.config import get_config

    cfg = get_config()
    engine = (engine or cfg.get("voice.wakeword.engine", "auto")).lower()
    model_cfg = str(cfg.get("voice.wakeword.model", "") or "")
    if engine == "none":
        return NoWake()
    if engine in ("auto", "livekit"):
        path = find_wake_model(model_cfg)
        if path is not None:
            try:
                return LiveKitWake(
                    str(path),
                    threshold=float(cfg.get("voice.wakeword.threshold", 0.5)),
                    debounce_s=float(cfg.get("voice.wakeword.debounce_s", 2.0)),
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("livekit-wakeword failed (%s); using transcript wake word", exc)
        elif engine == "livekit":
            log.warning("no wake word model found (set voice.wakeword.model); using transcript wake word")
    phrases = cfg.get("voice.wakeword.phrases", ["incanta"])
    if transcribe is None:
        from incanta.voice.stt import FasterWhisperSTT

        stt = FasterWhisperSTT(model=str(cfg.get("voice.wakeword.transcript_model", "tiny.en")), prompt="Hey Incanta.")
        transcribe = stt.transcribe
    return TranscriptWake(transcribe, list(phrases))
