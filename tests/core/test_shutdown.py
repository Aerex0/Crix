import asyncio
import threading
import time

from incanta.core import shutdown


def test_returns_quickly_when_a_worker_thread_is_stuck():
    release = threading.Event()

    async def main():
        asyncio.get_running_loop().run_in_executor(None, release.wait)
        await asyncio.sleep(0)
        return "done"

    start = time.monotonic()
    try:
        assert shutdown.run_bounded(main(), grace_s=0.2) == "done"
        assert time.monotonic() - start < 2
    finally:
        release.set()


def test_returns_quickly_when_a_task_ignores_cancellation():
    async def stubborn():
        while True:
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                continue

    async def main():
        asyncio.get_running_loop().create_task(stubborn())
        await asyncio.sleep(0)
        return 7

    start = time.monotonic()
    assert shutdown.run_bounded(main(), grace_s=0.2) == 7
    assert time.monotonic() - start < 2


def test_exit_check_does_nothing_without_stuck_threads(monkeypatch):
    monkeypatch.setattr(shutdown.os, "_exit", lambda code: (_ for _ in ()).throw(AssertionError("exited")))
    shutdown.exit_now_if_stuck(0)
