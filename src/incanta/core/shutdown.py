"""Run an async entry point and shut down within a few seconds, even when work is stuck.

``asyncio.run`` waits for every cancelled task and every ``to_thread`` call to
finish. A capture or accessibility call blocked in a worker thread then keeps
the process alive long after the user asked to quit.
"""

from __future__ import annotations

import asyncio
import atexit
import logging
import os
import sys
import threading
import warnings
from collections.abc import Coroutine
from typing import Any

log = logging.getLogger(__name__)

GRACE_S = 2.0


def run_bounded(main: Coroutine[Any, Any, Any], grace_s: float = GRACE_S) -> Any:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(main)
    finally:
        _close(loop, grace_s)


def _close(loop: asyncio.AbstractEventLoop, grace_s: float) -> None:
    try:
        pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            _, stuck = loop.run_until_complete(asyncio.wait(pending, timeout=grace_s))
            if stuck:
                log.debug("left %d task(s) running at exit", len(stuck))
        loop.run_until_complete(asyncio.wait([loop.create_task(loop.shutdown_asyncgens())], timeout=grace_s))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            loop.run_until_complete(loop.shutdown_default_executor(timeout=grace_s))
    finally:
        asyncio.set_event_loop(None)
        loop.close()


def exit_now_if_stuck(code: int) -> None:
    """Leave at once when a worker thread would keep the interpreter from exiting."""
    stuck = [t for t in threading.enumerate() if t is not threading.main_thread() and not t.daemon and t.is_alive()]
    if not stuck:
        return
    log.debug("exiting past stuck threads: %s", ", ".join(t.name for t in stuck))
    atexit._run_exitfuncs()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)
