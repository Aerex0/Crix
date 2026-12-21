"""Offline round trip: kokoro synthesizes, faster-whisper transcribes. No playback.

Skipped unless the models are already in the local caches (never downloads).
"""

import time

import pytest

from incanta.voice.audio import resample


def _cached_or_skip():
    from incanta.voice.models import models_dir

    d = models_dir()
    if not (d / "kokoro-v1.0.onnx").exists() or not (d / "voices-v1.0.bin").exists():
        pytest.skip("kokoro model not downloaded")
    try:
        from faster_whisper.utils import download_model

        download_model("tiny.en", local_files_only=True)
    except Exception:
        pytest.skip("faster-whisper tiny.en not cached")


def test_kokoro_whisper_roundtrip():
    _cached_or_skip()
    from incanta.voice.stt import FasterWhisperSTT
    from incanta.voice.tts import KokoroTTS

    tts = KokoroTTS()
    stt = FasterWhisperSTT(model="tiny.en", device="cpu")
    t0 = time.perf_counter()
    audio, rate = tts.synthesize("Open the browser and play some music.")
    t1 = time.perf_counter()
    text = stt.transcribe(resample(audio, rate, 16000)).lower()
    t2 = time.perf_counter()
    print(f"kokoro {1000 * (t1 - t0):.0f} ms, whisper tiny.en/cpu {1000 * (t2 - t1):.0f} ms: {text!r}")
    assert "browser" in text and "music" in text
