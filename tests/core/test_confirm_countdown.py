import asyncio

from incanta.core.confirm import ConfirmBroker


def _recorder():
    events = []

    def emit(kind, **data):
        events.append((kind, data))

    return events, emit


async def test_timeout_proceeds_or_cancels_by_policy():
    b = ConfirmBroker()
    events, emit = _recorder()
    assert await b.countdown("Pressing Send", 0.01, on_timeout="proceed", emit=emit) is True
    assert await b.countdown("Deleting", 0.01, on_timeout="cancel", emit=emit) is False
    kinds = [k for k, _ in events]
    assert kinds == ["confirm_countdown", "confirm_result", "confirm_countdown", "confirm_result"]
    start = events[0][1]
    assert set(start) >= {"id", "prompt", "seconds", "risk", "on_timeout"} and start["seconds"] == 0.01
    assert events[1][1]["how"] == "timeout" and events[1][1]["id"] == start["id"]


async def test_cancel_and_now_buttons():
    b = ConfirmBroker()
    task = asyncio.create_task(b.countdown("Pressing Send", 5, on_timeout="proceed"))
    await asyncio.sleep(0)
    assert b.countdown_pending["prompt"] == "Pressing Send"
    assert b.answer(False)
    assert await task is False
    task = asyncio.create_task(b.countdown("Pressing Send", 5, on_timeout="cancel"))
    await asyncio.sleep(0)
    b.answer(True)
    assert await task is True
    assert b.countdown_pending is None


async def test_voice_answers():
    b = ConfirmBroker()
    events, emit = _recorder()
    task = asyncio.create_task(b.countdown("Pressing Send", 5, emit=emit))
    await asyncio.sleep(0)
    assert b.answer_text("uh, what") is None
    assert b.answer_text("no wait") is False
    assert await task is False
    assert events[-1][1]["how"] == "voice"


async def test_answer_by_id_targets_one_question():
    b = ConfirmBroker()
    first = asyncio.create_task(b.countdown("one", 5, cid="a"))
    second = asyncio.create_task(b.countdown("two", 5, cid="b"))
    await asyncio.sleep(0)
    assert b.answer(True, id="b")
    assert await second is True
    assert not b.answer(True, id="zzz")
    b.answer(False)
    assert await first is False


async def test_plain_wait_still_works():
    b = ConfirmBroker()
    task = asyncio.create_task(b.wait("ok?", 2, timeout=5))
    await asyncio.sleep(0)
    assert b.pending == "ok?"
    b.answer(True)
    assert await task is True
    assert await b.wait("again?", 2, timeout=0.01) is False
    assert b.answer_text("yes") is None  # nothing pending
