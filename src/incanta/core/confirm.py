"""Confirmation broker: one pending yes/no question, many ways to answer it.

A tool asks ``ctx.require(...)`` → ``ToolContext.confirm`` emits a ``confirm``
event and calls the runtime's ``confirm_fn``. Runtimes use ``BROKER.wait`` as
(part of) their confirm_fn, and *any* surface can answer:

  * the voice runtime, after hearing "yes" / "no"
  * the overlay's buttons or the web/phone UI (``BROKER.answer(True)``)
  * the terminal prompt in ``incanta chat``

First answer wins; a timeout counts as "no".

``countdown`` is the non-blocking flavour for steps the user mostly wants to
happen: the overlay shows "Pressing Send in 3… [Cancel] [Now]" (event
``confirm_countdown``), voice "no"/"yes" and the buttons answer it through the
same ``answer`` call, and an unanswered countdown follows its timeout policy
(``proceed`` or ``cancel``) instead of always meaning "no".
"""

from __future__ import annotations

import asyncio
import itertools
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

YES = re.compile(r"\b(yes|yeah|yep|yup|sure|ok(ay)?|do it|go ahead|confirm(ed)?|proceed|affirmative|please do|haan|ha)\b", re.I)
NO = re.compile(r"\b(no|nope|nah|don'?t|stop|cancel|abort|never ?mind|wait|negative|nahi)\b", re.I)


def parse_yes_no(text: str) -> bool | None:
    """Interpret a spoken answer. Returns None if unclear. "No" wins ties."""
    whole = text.strip().strip(".!").lower()
    if whole == "y":
        return True
    if whole == "n":
        return False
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
    id: str = ""
    deadline: float | None = None   # monotonic time a countdown runs out
    on_timeout: str = "cancel"
    how: str = ""                   # how it was resolved: now | cancel | voice | timeout


_ids = itertools.count(1)
EmitFn = Callable[..., Any]


class ConfirmBroker:
    def __init__(self) -> None:
        self._pending: list[_Pending] = []

    @property
    def pending(self) -> str | None:
        return self._pending[0].prompt if self._pending else None

    @property
    def countdown_pending(self) -> dict[str, Any] | None:
        """The running countdown (id, prompt, seconds left), for UIs that join late."""
        for p in self._pending:
            if p.deadline is not None and not p.future.done():
                left = max(0.0, p.deadline - time.monotonic())
                return {"id": p.id, "prompt": p.prompt, "seconds": round(left, 1), "on_timeout": p.on_timeout}
        return None

    async def countdown(self, prompt: str, seconds: float = 3.0, *, risk: int = 2, on_timeout: str = "cancel",
                        emit: EmitFn | None = None, cid: str | None = None) -> bool:
        """Show a countdown and return whether the step should go ahead.

        Cancel / "no" → False, Now / "yes" → True, no answer within ``seconds``
        → True only when ``on_timeout == "proceed"``. Emits ``confirm_countdown``
        {id, prompt, seconds, risk, on_timeout} first and ``confirm_result``
        {id, approved, how} at the end through ``emit`` (e.g. ``ctx.emit``).
        """
        proceed = str(on_timeout).lower() == "proceed"
        p = _Pending(prompt, int(risk), id=cid or f"cd{next(_ids)}", on_timeout="proceed" if proceed else "cancel")
        p.deadline = time.monotonic() + max(0.0, float(seconds))
        self._pending.append(p)
        if emit is not None:
            emit("confirm_countdown", id=p.id, prompt=prompt, seconds=float(seconds), risk=int(risk),
                 on_timeout=p.on_timeout)
        try:
            approved = await asyncio.wait_for(asyncio.shield(p.future), max(0.0, float(seconds)))
        except asyncio.TimeoutError:
            approved, p.how = proceed, "timeout"
        finally:
            if p in self._pending:
                self._pending.remove(p)
        if emit is not None:
            emit("confirm_result", id=p.id, approved=bool(approved), how=p.how or ("now" if approved else "cancel"))
        return bool(approved)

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

    def answer(self, approved: bool, id: str | None = None, how: str | None = None) -> bool:
        """Resolve the oldest pending question (or the one with ``id``).

        Returns False if nothing matching was pending.
        """
        for p in self._pending:
            if not p.future.done() and (id is None or p.id == id):
                p.how = how or ("now" if approved else "cancel")
                p.future.set_result(bool(approved))
                return True
        return False

    def answer_text(self, text: str) -> bool | None:
        """Answer from speech ("no, stop" / "yes go"). Returns the answer, or None if unclear or nothing pending."""
        verdict = parse_yes_no(text)
        if verdict is None or not self.answer(verdict, how="voice"):
            return None
        return verdict

    def cancel_all(self) -> None:
        for p in self._pending:
            if not p.future.done():
                p.future.set_result(False)


BROKER = ConfirmBroker()
