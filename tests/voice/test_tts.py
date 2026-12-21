import shutil
import struct

import numpy as np
import pytest

from incanta.voice.tts import EspeakTTS, FallbackTTS, parse_wav


class Boom:
    name = "boom"

    def synthesize(self, text):
        raise RuntimeError("synth failed")


class Good:
    name = "good"

    def synthesize(self, text):
        return np.ones(10, np.float32), 16000


def broken_factory():
    raise RuntimeError("model missing")


def test_falls_back_on_load_failure():
    t = FallbackTTS([("kokoro", broken_factory), ("espeak", Good)])
    audio, rate = t.synthesize("hi")
    assert rate == 16000 and t.current == "good"
    assert "kokoro: model missing" in t.failures[0]


def test_falls_back_on_synth_failure_and_sticks():
    calls = []

    def good():
        calls.append(1)
        return Good()

    t = FallbackTTS([("boom", Boom), ("good", good)])
    t.synthesize("a")
    t.synthesize("b")
    assert t.current == "good" and len(calls) == 1


def test_all_engines_fail_raises():
    t = FallbackTTS([("boom", Boom)])
    with pytest.raises(RuntimeError):
        t.synthesize("a")


def test_parse_streamed_wav_with_bogus_sizes():
    pcm = (np.sin(np.arange(100)) * 1000).astype("<i2").tobytes()
    hdr = b"RIFF" + struct.pack("<I", 0x7FFFFFFF) + b"WAVE"
    fmt = b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, 22050, 44100, 2, 16)
    data = b"data" + struct.pack("<I", 0x7FFFFFFF) + pcm
    audio, rate = parse_wav(hdr + fmt + data)
    assert rate == 22050 and audio.size == 100


@pytest.mark.skipif(not shutil.which("espeak-ng"), reason="espeak-ng missing")
def test_espeak_synthesizes():
    audio, rate = EspeakTTS().synthesize("Testing one two three.")
    assert rate > 8000 and audio.size > rate * 0.5 and np.abs(audio).max() > 0.05


def test_earcons_are_quiet_and_short():
    from incanta.voice.earcons import earcon

    for name in ("wake", "done", "error", "listen", "stop"):
        audio, rate = earcon(name, 0.25)
        assert audio.size < rate * 0.5 and np.abs(audio).max() <= 0.2501
