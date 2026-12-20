import asyncio

import numpy as np
import pytest

from incanta.core.confirm import ConfirmBroker
from incanta.voice.runtime import speakable_prompt, voice_confirm


def make(answers, listen_delay=0.0):
    spoken, heard = [], list(answers)

    async def speak(text):
        spoken.append(text)

    async def listen(timeout):
        await asyncio.sleep(listen_delay)
        if not heard:
            return None
        return np.full(1600, 0.1, np.float32) if heard[0] is not None else None

    def transcribe(audio):
        return heard.pop(0)

    return spoken, speak, listen, transcribe


async def test_yes_by_voice():
    broker = ConfirmBroker()
    spoken, speak, listen, tr = make(["Yeah, go ahead."])
    assert await voice_confirm("delete ~/x", 3, speak=speak, listen=listen, transcribe=tr, broker=broker)
    assert "delete" in spoken[0] and broker.pending is None


async def test_no_wins_ties():
    broker = ConfirmBroker()
    _, speak, listen, tr = make(["yes, no, don't"])
    assert not await voice_confirm("shutdown", 3, speak=speak, listen=listen, transcribe=tr, broker=broker)


async def test_unclear_then_yes_reprompts():
    broker = ConfirmBroker()
    spoken, speak, listen, tr = make(["banana", "yes"])
    assert await voice_confirm("install vlc", 2, speak=speak, listen=listen, transcribe=tr, broker=broker)
    assert spoken[-1] == "Sorry, yes or no?"


async def test_unclear_twice_denies():
    broker = ConfirmBroker()
    _, speak, listen, tr = make(["banana", "potato"])
    assert not await voice_confirm("x", 2, speak=speak, listen=listen, transcribe=tr, broker=broker)


async def test_ui_answer_beats_voice():
    broker = ConfirmBroker()
    _, speak, listen, tr = make(["no"], listen_delay=0.5)

    async def click():
        await asyncio.sleep(0.05)
        assert broker.answer(True)

    clicker = asyncio.create_task(click())
    assert await voice_confirm("x", 2, speak=speak, listen=listen, transcribe=tr, broker=broker)
    await clicker


async def test_silence_denies():
    broker = ConfirmBroker()
    _, speak, listen, tr = make([])
    assert not await voice_confirm("x", 2, speak=speak, listen=listen, transcribe=tr, broker=broker)


@pytest.mark.parametrize("raw,expect", [
    ("run_command(command='rm -rf ~/tmp')", "run command: rm -rf ~/tmp. Should I go ahead?"),
    ("Delete 3 files?", "Delete 3 files?"),
])
def test_speakable_prompt(raw, expect):
    assert speakable_prompt(raw) == expect
