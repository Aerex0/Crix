import numpy as np
import pytest
from voicefakes import silence, speechlike

from incanta.voice.audio import FRAME_SAMPLES, RingBuffer
from incanta.voice.vad import EndKind, EndpointConfig, Endpointer, EnergyVAD


def run(endpointer, vad, frames):
    events = []
    for f in frames:
        ev = endpointer.feed(f, vad.prob(f))
        if ev:
            events.append(ev)
    return events


def test_energy_endpointing_speech_vs_silence():
    vad = EnergyVAD()
    ep = Endpointer(EndpointConfig(silence_ms=320, min_speech_ms=160, preroll_ms=200))
    frames = silence(30) + speechlike(40) + silence(20)
    events = run(ep, vad, frames)
    kinds = [e.kind for e in events]
    assert kinds == [EndKind.START, EndKind.END]
    dur = events[1].duration
    # ~1.28 s of speech, plus pre-roll and the 150 ms tail we keep
    assert 1.2 < dur < 1.9, dur


def test_silence_only_never_triggers():
    vad = EnergyVAD()
    ep = Endpointer(EndpointConfig())
    assert run(ep, vad, silence(200)) == []


def test_short_click_is_ignored():
    vad = EnergyVAD()
    ep = Endpointer(EndpointConfig(min_speech_ms=200))
    frames = silence(30) + speechlike(3) + silence(30)
    assert run(ep, vad, frames) == []


def test_max_speech_cuts_long_utterance():
    vad = EnergyVAD()
    ep = Endpointer(EndpointConfig(max_speech_s=1.0, min_speech_ms=64))
    events = run(ep, vad, silence(20) + speechlike(80))
    ends = [e for e in events if e.kind is EndKind.END]
    assert ends and all(e.duration <= 1.4 for e in ends)


def test_flush_and_seed():
    ep = Endpointer(EndpointConfig())
    assert ep.flush() is None
    ep.seed(np.ones(8000, np.float32) * 0.1, in_speech=True)
    ev = ep.flush()
    assert ev is not None and ev.audio.size == 8000


def test_ring_buffer_wraps():
    rb = RingBuffer(10)
    rb.write(np.arange(7, dtype=np.float32))
    rb.write(np.arange(7, 14, dtype=np.float32))
    assert rb.read_last(4).tolist() == [10, 11, 12, 13]
    assert rb.read_last(100).tolist() == list(range(4, 14))


def _silero_or_skip():
    from incanta.voice.models import models_dir
    from incanta.voice.vad import SileroVAD

    path = models_dir() / "silero_vad.onnx"
    if not path.exists():
        pytest.skip("silero_vad.onnx not downloaded")
    return SileroVAD(str(path))


def test_silero_silence_is_not_speech():
    vad = _silero_or_skip()
    probs = [vad.prob(f) for f in silence(30)]
    assert max(probs) < 0.3


def test_silero_detects_espeak_speech():
    import shutil

    if not shutil.which("espeak-ng"):
        pytest.skip("espeak-ng missing")
    vad = _silero_or_skip()
    from incanta.voice.audio import resample
    from incanta.voice.tts import EspeakTTS

    audio, rate = EspeakTTS().synthesize("Hello there, this is a voice activity test.")
    audio = resample(audio, rate, 16000)
    frames = silence(20) + [audio[i:i + FRAME_SAMPLES] for i in range(0, audio.size - FRAME_SAMPLES, FRAME_SAMPLES)] + silence(30)
    ep = Endpointer(EndpointConfig(silence_ms=500))
    kinds = [e.kind for e in run(ep, vad, frames)]
    assert kinds[:1] == [EndKind.START] and EndKind.END in kinds
