import time
from pathlib import Path

import numpy as np
import pytest
from voicefakes import silence, speechlike

from incanta.voice.wakeword import TranscriptWake, match_wake


@pytest.mark.parametrize("text,ok,rest", [
    ("Hey Incanta, open Firefox.", True, "open Firefox."),
    ("Hey in canta, open files.", True, "open files."),
    ("Okay incanta what time is it", True, "what time is it"),
    ("Encanta!", True, ""),
    ("I live in Canada now", False, ""),
    ("I can't do it", False, ""),
    ("Chris is here", False, ""),
    ("I told incanta about it", False, ""),
    ("hello world", False, ""),
])
def test_match_wake(text, ok, rest):
    assert match_wake(text) == (ok, rest)


def test_transcript_engine_hits_on_segment():
    seen = []

    def transcribe(audio):
        seen.append(audio.size)
        return "Hey Incanta, turn the volume up."

    eng = TranscriptWake(transcribe)
    prob = lambda f: 0.9 if np.abs(f).mean() > 0.05 else 0.0  # noqa: E731
    hit = None
    for f in silence(10) + speechlike(30) + silence(20):
        hit = hit or eng.process(f, prob(f))
    deadline = time.time() + 2
    while hit is None and time.time() < deadline:
        hit = eng.process(silence(1)[0], 0.0)
        time.sleep(0.01)
    eng.close()
    assert hit is not None and hit.remainder == "turn the volume up." and hit.audio is not None
    assert len(seen) == 1


def test_livekit_engine_quiet_on_silence():
    model = Path(__file__).resolve().parents[2] / "models" / "hey_livekit.onnx"
    if not model.exists():
        pytest.skip("no livekit model")
    from incanta.voice.wakeword import LiveKitWake

    eng = LiveKitWake(str(model))
    scores = eng.model.predict(np.zeros(32000, np.float32))
    assert all(v < 0.5 for v in scores.values())
    # VAD-gated: no inference is submitted on silence
    for f in silence(40):
        assert eng.process(f, 0.0) is None
    assert not eng._worker.busy
    eng.close()
