"""Text-to-speech.

``get_tts().synthesize(text) -> (float32 mono array, sample_rate)``;
``speak(text)`` plays it (blocking).

Engines (``voice.tts.engine``; "auto" tries them in this order):
  * ``kokoro``: Kokoro-82M on onnxruntime. Natural, fast on CPU. Model files
    download into ``cache_dir/models`` on first use.
  * ``piper``: the ``piper`` / ``piper-tts`` binary with a ``.onnx`` voice.
  * ``espeak``: espeak-ng. Robotic but always there; the last resort.
  * ``openai-compatible``: any ``/audio/speech`` endpoint.

``FallbackTTS`` wraps the chain: if an engine fails to load or to synthesize,
the next one takes over, so Incanta never goes mute.

Config:
    voice.tts.engine        = "auto"      # auto | kokoro | piper | espeak | openai-compatible
    voice.tts.voice         = "af_heart"  # kokoro voice
    voice.tts.speed         = 1.1
    voice.tts.lang          = "en-us"
    voice.tts.kokoro_model  = "fp32"      # fp32 (310 MB, fastest on CPU) | fp16 (169 MB) | int8 (88 MB, small but ~6x slower on CPU)
    voice.tts.piper_model   = ""          # path to a piper .onnx voice
    voice.tts.espeak_voice  = "en-us"
    voice.tts.base_url      = ""          # openai-compatible
    voice.tts.api_key_env   = "OPENAI_API_KEY"
    voice.tts.api_model     = "gpt-4o-mini-tts"
    voice.tts.api_voice     = "alloy"
"""

from __future__ import annotations

import io
import json
import logging
import os
import shutil
import struct
import subprocess
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Callable, Protocol

import numpy as np

log = logging.getLogger("incanta.voice.tts")

KOKORO_BASE = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/"
KOKORO_FILES = {
    "int8": ("kokoro-v1.0.int8.onnx", 80_000_000),
    "fp16": ("kokoro-v1.0.fp16.onnx", 150_000_000),
    "fp32": ("kokoro-v1.0.onnx", 300_000_000),
}
KOKORO_VOICES = ("voices-v1.0.bin", 25_000_000)

Audio = tuple[np.ndarray, int]


class TTS(Protocol):
    name: str

    def synthesize(self, text: str) -> Audio: ...


# ------------------------------------------------------------------ kokoro
class KokoroTTS:
    name = "kokoro"

    def __init__(self, voice: str = "af_heart", speed: float = 1.1, lang: str = "en-us", variant: str = "fp32") -> None:
        import onnxruntime as ort
        from kokoro_onnx import Kokoro

        from incanta.voice.models import ensure_file

        fname, min_bytes = KOKORO_FILES.get(variant, KOKORO_FILES["fp32"])
        model = ensure_file(fname, KOKORO_BASE + fname, min_bytes=min_bytes)
        voices = ensure_file(KOKORO_VOICES[0], KOKORO_BASE + KOKORO_VOICES[0], min_bytes=KOKORO_VOICES[1])
        # GPU when onnxruntime-gpu is installed, else CPU.
        if "CUDAExecutionProvider" in ort.get_available_providers() and hasattr(ort, "preload_dlls"):
            try:
                ort.preload_dlls()  # load CUDA/cuDNN from the nvidia-* wheels in the venv
            except Exception:  # noqa: BLE001
                log.debug("onnxruntime preload_dlls failed", exc_info=True)
        providers = [p for p in ("CUDAExecutionProvider", "CPUExecutionProvider") if p in ort.get_available_providers()]
        opts = ort.SessionOptions()
        opts.log_severity_level = 3
        session = ort.InferenceSession(str(model), sess_options=opts, providers=providers)
        self.provider = session.get_providers()[0]
        self._k = Kokoro.from_session(session, str(voices))
        available = set(self._k.get_voices())
        if voice not in available:
            log.warning("kokoro voice %r not found; using af_heart", voice)
            voice = "af_heart" if "af_heart" in available else sorted(available)[0]
        self.voice, self.speed, self.lang = voice, float(speed), lang
        self._lock = threading.Lock()  # one onnx run at a time keeps latency predictable

    def synthesize(self, text: str) -> Audio:
        with self._lock:
            audio, rate = self._k.create(text, voice=self.voice, speed=self.speed, lang=self.lang)
        return np.asarray(audio, dtype=np.float32).reshape(-1), int(rate)


# ------------------------------------------------------------------- piper
class PiperTTS:
    name = "piper"

    def __init__(self, model: str) -> None:
        self.binary = shutil.which("piper") or shutil.which("piper-tts")
        if not self.binary:
            raise RuntimeError("piper binary not found")
        path = Path(model).expanduser()
        if not model or not path.exists():
            raise RuntimeError("voice.tts.piper_model must point to a piper .onnx voice")
        self.model = str(path)
        meta = Path(self.model + ".json")
        self.rate = 22050
        if meta.exists():
            self.rate = int(json.loads(meta.read_text()).get("audio", {}).get("sample_rate", 22050))

    def synthesize(self, text: str) -> Audio:
        proc = subprocess.run(
            [self.binary, "--model", self.model, "--output_raw"],
            input=text.encode(), capture_output=True, timeout=60, check=True,
        )
        return np.frombuffer(proc.stdout, dtype="<i2").astype(np.float32) / 32768.0, self.rate


# ------------------------------------------------------------------ espeak
def parse_wav(data: bytes) -> Audio:
    """Parse 16-bit PCM WAV, tolerating streamed headers with bogus sizes (espeak --stdout)."""
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise ValueError("not a WAV file")
    pos, rate, channels = 12, 22050, 1
    while pos + 8 <= len(data):
        cid, size = data[pos:pos + 4], struct.unpack("<I", data[pos + 4:pos + 8])[0]
        body = pos + 8
        if cid == b"fmt ":
            channels, rate = struct.unpack("<HI", data[body + 2:body + 8])
        elif cid == b"data":
            pcm = data[body:]
            pcm = pcm[: len(pcm) // 2 * 2]
            audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
            if channels > 1:
                audio = audio[: audio.size // channels * channels].reshape(-1, channels).mean(axis=1)
            return audio, int(rate)
        pos = body + size + (size & 1)
    raise ValueError("WAV has no data chunk")


class EspeakTTS:
    name = "espeak"

    def __init__(self, voice: str = "en-us", speed: float = 1.0) -> None:
        self.binary = shutil.which("espeak-ng") or shutil.which("espeak")
        if not self.binary:
            raise RuntimeError("espeak-ng not installed")
        self.voice = voice
        self.wpm = int(170 * speed)

    def synthesize(self, text: str) -> Audio:
        proc = subprocess.run(
            [self.binary, "--stdout", "-v", self.voice, "-s", str(self.wpm), "--", text],
            capture_output=True, timeout=30, check=True,
        )
        return parse_wav(proc.stdout)


# ------------------------------------------------------- openai-compatible
class OpenAICompatTTS:
    name = "openai-compatible"

    def __init__(self, base_url: str, api_key: str, model: str, voice: str, speed: float = 1.0) -> None:
        import httpx

        if not base_url:
            raise RuntimeError("voice.tts.base_url is not set")
        self.url = base_url.rstrip("/") + "/audio/speech"
        self.model, self.voice, self.speed = model, voice, speed
        self._client = httpx.Client(timeout=30, headers={"Authorization": f"Bearer {api_key}"} if api_key else {})

    def synthesize(self, text: str) -> Audio:
        resp = self._client.post(self.url, json={
            "model": self.model, "input": text, "voice": self.voice,
            "response_format": "wav", "speed": self.speed,
        })
        resp.raise_for_status()
        data = resp.content
        if data[:4] == b"RIFF":
            return parse_wav(data)
        import soundfile as sf

        audio, rate = sf.read(io.BytesIO(data), dtype="float32", always_2d=True)
        return audio.mean(axis=1), int(rate)


# ---------------------------------------------------------------- fallback
class FallbackTTS:
    """Tries engines in order; an engine that fails is skipped from then on."""

    name = "fallback"

    def __init__(self, factories: list[tuple[str, Callable[[], TTS]]]) -> None:
        self._factories = list(factories)
        self._engine: TTS | None = None
        self._lock = threading.Lock()
        self.failures: list[str] = []

    @property
    def current(self) -> str | None:
        return self._engine.name if self._engine else None

    def _load_next(self) -> TTS:
        while self._factories:
            label, factory = self._factories.pop(0)
            try:
                t0 = time.perf_counter()
                engine = factory()
                log.info("TTS engine %s ready in %.1fs", label, time.perf_counter() - t0)
                return engine
            except Exception as exc:  # noqa: BLE001
                self.failures.append(f"{label}: {exc}")
                log.warning("TTS engine %s unavailable: %s", label, exc)
        raise RuntimeError("no TTS engine available: " + "; ".join(self.failures))

    def load(self) -> TTS:
        with self._lock:
            if self._engine is None:
                self._engine = self._load_next()
            return self._engine

    def synthesize(self, text: str) -> Audio:
        while True:
            engine = self.load()
            try:
                return engine.synthesize(text)
            except Exception as exc:  # noqa: BLE001
                self.failures.append(f"{engine.name}: {exc}")
                log.warning("TTS engine %s failed (%s); switching", engine.name, exc)
                with self._lock:
                    if self._engine is engine:
                        self._engine = None
                        if not self._factories:
                            raise


def _factories(engine: str) -> list[tuple[str, Callable[[], TTS]]]:
    from incanta.config import get_config

    cfg = get_config()
    speed = float(cfg.get("voice.tts.speed", 1.1))
    lang = str(cfg.get("voice.tts.lang", "en-us"))
    table: dict[str, Callable[[], TTS]] = {
        "kokoro": lambda: KokoroTTS(
            voice=str(cfg.get("voice.tts.voice", "af_heart")), speed=speed, lang=lang,
            variant=str(cfg.get("voice.tts.kokoro_model", "fp32")),
        ),
        "piper": lambda: PiperTTS(str(cfg.get("voice.tts.piper_model", ""))),
        "espeak": lambda: EspeakTTS(str(cfg.get("voice.tts.espeak_voice", "en-us")), speed),
        "openai-compatible": lambda: OpenAICompatTTS(
            str(cfg.get("voice.tts.base_url", "")),
            os.environ.get(str(cfg.get("voice.tts.api_key_env", "OPENAI_API_KEY")), ""),
            str(cfg.get("voice.tts.api_model", "gpt-4o-mini-tts")),
            str(cfg.get("voice.tts.api_voice", "alloy")),
            speed,
        ),
    }
    order = ["kokoro", "piper", "espeak"]
    if engine in ("auto", ""):
        chain = order
    else:
        engine = "espeak" if engine == "espeak-ng" else engine
        chain = [engine] + [e for e in order if e != engine]
    return [(name, table[name]) for name in chain if name in table]


@lru_cache(maxsize=1)
def get_tts() -> FallbackTTS:
    from incanta.config import get_config

    return FallbackTTS(_factories(str(get_config().get("voice.tts.engine", "auto")).lower()))


def speak(text: str) -> None:
    """Synthesize and play ``text`` (blocking). For scripts and `incanta say`."""
    from incanta.voice.audio import Player
    from incanta.voice.chunker import chunk_text

    player = Player.from_config()
    try:
        for sentence in chunk_text([text]):
            audio, rate = get_tts().synthesize(sentence)
            player.play(audio, rate)  # queues; next sentence synthesizes while this plays
        player._idle.wait()  # noqa: SLF001
    finally:
        player.close()
