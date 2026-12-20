"""Confirmation broker: one pending yes/no question, many ways to answer it.

A tool asks ``ctx.require(...)`` → ``ToolContext.confirm`` emits a ``confirm``
event and calls the runtime's ``confirm_fn``. Runtimes use ``BROKER.wait`` as
(part of) their confirm_fn, and *any* surface can answer:

  * the voice runtime, after hearing "yes" / "no"
  * the overlay's buttons or the web/phone UI (``BROKER.answer(True)``)
  * the terminal prompt in ``incanta chat``

First answer wins; a timeout counts as "no".
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field

YES = re.compile(r"\b(yes|yeah|yep|yup|sure|ok(ay)?|do it|go ahead|confirm(ed)?|proceed|affirmative|please do|haan|ha)\b", re.I)
NO = re.compile(r"\b(no|nope|nah|don'?t|stop|cancel|abort|never ?mind|wait|negative|nahi)\b", re.I)


def parse_yes_no(text: str) -> bool | None:
    """Interpret a spoken answer. Returns None if unclear. "No" wins ties."""
    if NO.search(text):
        return False
    if YES.search(text):
        return True
    return None


@dataclass
class _Pending:
    prompt: str
    risk: int
    future: asyncio.Future[bool] = field(default_factory=lambda: asyncio.get_running_loop().create_future())


class ConfirmBroker:
    def __init__(self) -> None:
        self._pending: list[_Pending] = []

    @property
    def pending(self) -> str | None:
        return self._pending[0].prompt if self._pending else None

    async def wait(self, prompt: str, risk: int, timeout: float = 45.0) -> bool:
        p = _Pending(prompt, risk)
        self._pending.append(p)
        try:
            return await asyncio.wait_for(asyncio.shield(p.future), timeout)
        except asyncio.TimeoutError:
            return False
        finally:
            if p in self._pending:
                self._pending.remove(p)

    def answer(self, approved: bool) -> bool:
        """Resolve the oldest pending question. Returns False if nothing was pending."""
        for p in self._pending:
            if not p.future.done():
                p.future.set_result(bool(approved))
                return True
        return False

    def cancel_all(self) -> None:
        for p in self._pending:
            if not p.future.done():
                p.future.set_result(False)


BROKER = ConfirmBroker()
