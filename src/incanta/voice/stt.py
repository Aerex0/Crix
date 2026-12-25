"""Speech-to-text.

``get_stt().transcribe(audio_f32_16k) -> str`` (synchronous; runtimes call it
via ``asyncio.to_thread``).

Engines:
  * ``faster-whisper`` (default, local). CUDA float16 when a GPU works, else
    CPU int8. Greedy decoding, no timestamps: tuned for short commands.

Config:
    voice.stt.model        = "auto"     # auto = small.en on GPU, base.en on CPU; any faster-whisper name or path
    voice.stt.device       = "auto"     # auto | cuda | cpu
    voice.stt.compute_type = "auto"     # auto | float16 | int8_float16 | int8 | float32
    voice.stt.language     = "auto"     # auto | en | de | ...  (".en" models force en)
    voice.stt.beam_size    = 1
    voice.stt.prompt       = "Talking to Incanta, my Linux assistant."  # biases spelling of names
"""

from __future__ import annotations

import logging
import os
import re
import time
from functools import lru_cache
from typing import Protocol

import numpy as np

from incanta.voice.audio import SAMPLE_RATE

log = logging.getLogger("incanta.voice.stt")

# Phrases Whisper invents on noise / silence.
_HALLUCINATIONS = {
    "", "you", "thank you", "thanks for watching", "thank you for watching", "bye",
    "subtitles by the amara.org community", "please subscribe", ".", "uh", "um", "hmm",
}

class STT(Protocol):
    name: str

    def transcribe(self, audio: np.ndarray) -> str: ...


def clean_transcript(text: str) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    norm = re.sub(r"[^\w\s']", "", text.lower()).strip()
    return "" if norm in _HALLUCINATIONS else text


def _preload_cuda_libs() -> None:
    """CTranslate2 needs CUDA 12 cuBLAS + cuDNN 9. If they came from pip wheels
    (``nvidia-cublas-cu12``, ``nvidia-cudnn-cu12``) they are not on the loader
    path; load them by absolute path so no LD_LIBRARY_PATH is needed."""
    import ctypes
    import glob
    import importlib

    for pkg, pattern in (("nvidia.cublas", "libcublas*.so.*"), ("nvidia.cudnn", "libcudnn*.so.*")):
        try:
            mod = importlib.import_module(pkg)
        except ImportError:
            continue
        for base in getattr(mod, "__path__", []):
            for lib in sorted(glob.glob(os.path.join(base, "lib", pattern)), key=len):
                try:
                    ctypes.CDLL(lib, mode=ctypes.RTLD_GLOBAL)
                except OSError:
                    pass


def _cuda_available() -> bool:
    try:
        import ctranslate2

        if ctranslate2.get_cuda_device_count() <= 0:
            return False
    except Exception:  # noqa: BLE001
        return False
    _preload_cuda_libs()
    import ctypes

    try:
        ctypes.CDLL("libcublas.so.12")
    except OSError:
        log.info("GPU found but CUDA 12 cuBLAS is missing; whisper runs on CPU "
                 "(`uv pip install nvidia-cublas-cu12 nvidia-cudnn-cu12` enables the GPU)")
        return False
    return True


class FasterWhisperSTT:
    name = "faster-whisper"

    def __init__(
        self,
        model: str = "auto",
        device: str = "auto",
        compute_type: str = "auto",
        language: str = "auto",
        beam_size: int = 1,
        prompt: str | None = None,
        warmup: bool = True,
    ) -> None:
        from faster_whisper import WhisperModel

        want_cuda = device == "cuda" or (device == "auto" and _cuda_available())
        attempts: list[tuple[str, str]] = []
        if want_cuda:
            attempts.append(("cuda", "float16" if compute_type == "auto" else compute_type))
        attempts.append(("cpu", "int8" if compute_type in ("auto", "float16", "int8_float16") else compute_type))
        last: Exception | None = None
        for dev, ctype in attempts:
            name = model if model != "auto" else ("small.en" if dev == "cuda" else "base.en")
            try:
                t0 = time.perf_counter()
                self.model = WhisperModel(name, device=dev, compute_type=ctype)
                self.device, self.compute_type, self.model_name = dev, ctype, name
                self.language = None if language in ("", "auto") else language
                if name.endswith(".en"):
                    self.language = "en"
                self.beam_size = max(1, int(beam_size))
                self.prompt = prompt or None
                if warmup:  # also proves the CUDA libraries really load
                    self.transcribe(np.zeros(SAMPLE_RATE // 2, dtype=np.float32))
                log.info("faster-whisper %s on %s/%s ready in %.1fs", name, dev, ctype, time.perf_counter() - t0)
                return
            except Exception as exc:  # noqa: BLE001
                last = exc
                log.warning("faster-whisper %s on %s failed: %s", name, dev, exc)
        raise RuntimeError(f"faster-whisper could not load: {last}")

    def transcribe(self, audio: np.ndarray) -> str:
        audio = np.asarray(audio, dtype=np.float32).reshape(-1)
        if audio.size < SAMPLE_RATE // 10:
            return ""
        segments, _info = self.model.transcribe(
            audio,
            language=self.language,
            beam_size=self.beam_size,
            best_of=1,
            temperature=0.0,
            condition_on_previous_text=False,
            without_timestamps=True,
            vad_filter=False,
            initial_prompt=self.prompt,
        )
        parts = [
            s.text for s in segments
            if not (s.no_speech_prob > 0.6 and s.avg_logprob < -1.0)
        ]
        return clean_transcript(" ".join(parts))


def build_stt(engine: str | None = None) -> STT:
    from incanta.config import get_config

    cfg = get_config()
    language = str(cfg.get("voice.stt.language", "auto"))
    prompt = cfg.get("voice.stt.prompt", "Talking to Incanta, my Linux assistant.")
    return FasterWhisperSTT(
        model=str(cfg.get("voice.stt.model", "auto")),
        device=str(cfg.get("voice.stt.device", "auto")),
        compute_type=str(cfg.get("voice.stt.compute_type", "auto")),
        language=language,
        beam_size=int(cfg.get("voice.stt.beam_size", 1)),
        prompt=prompt,
    )


@lru_cache(maxsize=1)
def get_stt() -> STT:
    """The configured engine. A failing API engine falls back to local whisper."""
    try:
        return build_stt()
    except Exception as exc:  # noqa: BLE001
        log.warning("STT engine failed (%s); falling back to local faster-whisper", exc)
        return build_stt("faster-whisper")
