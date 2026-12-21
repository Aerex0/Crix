"""Wait for the UI to react to an action, instead of sleeping a fixed time.

After pressing a button the agent wants the *first* sign that the screen
changed, not a blind 450 ms nap. Three signals, best first:

1. **Frame ring** (``incanta.perception.capture``): the first captured frame
   that differs, timestamped after the input. Exact and cheap when capture runs.
2. **Accessibility events** from the helper: focus, name, children, state and
   text changes of the app we just acted on. Often under 50 ms.
3. **Screenshot diff**: tiny grim thumbnails polled until one differs. Works for
   apps with no accessibility tree; costs a few grabs.

All three report "nothing changed" explicitly, so the model hears "Return did
not submit" instead of assuming success.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import shutil
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Callable

from incanta.perception import atspi

log = logging.getLogger("incanta.perception.settle")


def _cfg(key: str, default: Any) -> Any:
    try:
        from incanta.config import get_config

        return get_config().get(key, default)
    except Exception:  # noqa: BLE001
        return default


@dataclass(frozen=True)
class Settle:
    changed: bool
    waited_ms: int      # changed: ms from ``since`` to the first change seen; else ms spent waiting
    how: str            # "frames" | "atspi" | "screenshot" | "none"
    detail: str = ""    # e.g. the event kind that fired

    def describe(self) -> str:
        """Short sentence for a tool result."""
        if self.how == "none":
            return "could not tell whether the screen changed"
        if self.changed:
            extra = f", {self.detail}" if self.detail else ""
            return f"screen reacted after {self.waited_ms} ms ({self.how}{extra})"
        return f"nothing changed on screen within {self.waited_ms} ms"


def _ms(a: float, b: float) -> int:
    return max(0, int(round((b - a) * 1000)))


# ---------------------------------------------------------------------------
# 1. Frame ring
# ---------------------------------------------------------------------------


def _ring(ctx: Any) -> Any:
    try:
        from incanta.perception.capture import get_ring  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - capture may not be built or may lack a backend
        return None
    try:
        return get_ring(ctx)
    except Exception:  # noqa: BLE001
        log.debug("frame ring unavailable", exc_info=True)
        return None


async def _via_ring(ring: Any, since: float, timeout: float) -> Settle:
    start = time.monotonic()
    frame = ring.latest_change_after(since)
    if frame is None:
        frame = await ring.wait_change_after(since, timeout)
    if frame is not None:
        return Settle(True, _ms(since, float(getattr(frame, "t", time.monotonic()))), "frames")
    return Settle(False, _ms(start, time.monotonic()), "frames")


# ---------------------------------------------------------------------------
# 2. Accessibility events
# ---------------------------------------------------------------------------


def _atspi_pid(ctx: Any) -> int | None:
    """The pid to listen to, only when the last element table is from the focused window.

    Events can only prove a change in apps on the accessibility bus; for anything
    else silence means nothing, so we fall through to pixels.
    """
    st = getattr(ctx, "state", None)
    table = st.get("element_table") if isinstance(st, dict) else None
    pid = int(getattr(table, "pid", 0) or 0)
    if not pid or getattr(table, "error", ""):
        return None
    try:
        win = atspi.active_window()
    except Exception:  # noqa: BLE001
        win = None
    wpid = getattr(win, "pid", None)
    if wpid and int(wpid) != pid:
        # Focus moved to another window: that alone is a reaction, but the
        # caller's frame/screenshot path is the honest way to time it.
        return None
    return pid


async def _via_atspi(pid: int, since: float, timeout: float) -> Settle | None:
    start = time.monotonic()

    def call() -> dict[str, Any]:
        return atspi.client().request("wait_change", timeout=timeout + 2.0, since=since, pid=pid,
                                      timeout_ms=int(timeout * 1000))

    try:
        resp = await asyncio.to_thread(call)
    except Exception as e:  # noqa: BLE001
        log.debug("atspi settle failed: %s", e)
        return None
    if not resp.get("ok"):
        return None
    if resp.get("changed"):
        t = resp.get("t")
        waited = _ms(since, float(t)) if isinstance(t, (int, float)) else _ms(start, time.monotonic())
        return Settle(True, waited, "atspi", str(resp.get("kind") or ""))
    return Settle(False, _ms(start, time.monotonic()), "atspi")


# ---------------------------------------------------------------------------
# 3. Screenshot diff
# ---------------------------------------------------------------------------


def _grim_thumb() -> bytes | None:
    """A ~1/10-scale PPM of the screen: enough to see a dialog open, ~10 ms to hash."""
    if not shutil.which("grim"):
        return None
    try:
        r = subprocess.run(["grim", "-s", "0.1", "-t", "ppm", "-"], capture_output=True, timeout=2)
    except Exception:  # noqa: BLE001
        return None
    return r.stdout if r.returncode == 0 and r.stdout else None


def _pil_thumb() -> bytes | None:
    try:
        from incanta.perception import screen

        img = screen.capture()
        img.thumbnail((192, 192))
        return img.convert("L").tobytes()
    except Exception:  # noqa: BLE001
        return None


def _thumb() -> bytes | None:
    return _grim_thumb() or _pil_thumb()


def _differs(a: bytes, b: bytes, threshold: float) -> bool:
    """True when enough of the thumbnail changed; ignores a blinking caret or clock digit."""
    if len(a) != len(b):
        return True
    if hashlib.blake2b(a, digest_size=16).digest() == hashlib.blake2b(b, digest_size=16).digest():
        return False
    step = max(1, len(a) // 20000)
    diff = sum(1 for i in range(0, len(a), step) if abs(a[i] - b[i]) > 24)
    return diff / max(1, len(range(0, len(a), step))) >= threshold


async def _via_screenshot(since: float, timeout: float, thumb: Callable[[], bytes | None] = _thumb) -> Settle:
    start = time.monotonic()
    first = await asyncio.to_thread(thumb)
    if first is None:
        return Settle(False, 0, "none", "no screenshot backend")
    threshold = float(_cfg("perception.settle.diff_threshold", 0.002))
    interval = float(_cfg("perception.settle.poll_interval", 0.08))
    deadline = start + timeout
    while time.monotonic() < deadline:
        await asyncio.sleep(interval)
        cur = await asyncio.to_thread(thumb)
        if cur is not None and _differs(first, cur, threshold):
            return Settle(True, _ms(since, time.monotonic()), "screenshot")
    return Settle(False, _ms(start, time.monotonic()), "screenshot")


# ---------------------------------------------------------------------------
# Public
# ---------------------------------------------------------------------------


async def wait_settle(ctx: Any, since: float, timeout: float = 2.0) -> Settle:
    """Wait for the first UI change after ``since`` (a ``time.monotonic()`` taken just before input).

    Returns as soon as a change is seen, or after ``timeout`` with ``changed=False``.
    The screenshot fallback only sees changes that happen after it starts, so call
    this right after posting input.
    """
    timeout = max(0.05, min(float(timeout), 15.0))
    ring = _ring(ctx)
    if ring is not None:
        try:
            return await _via_ring(ring, since, timeout)  # the ring posts screen_reacted itself
        except Exception:  # noqa: BLE001
            log.debug("frame ring settle failed", exc_info=True)
    res = None
    if atspi.enabled() and _cfg("perception.settle.atspi_events", True):
        pid = _atspi_pid(ctx)
        if pid:
            res = await _via_atspi(pid, since, timeout)
    if res is None:
        res = await _via_screenshot(since, timeout)
    if res.changed:
        _reacted(ctx, since, res)
    return res


def _reacted(ctx: Any, since: float, res: Settle) -> None:
    """Post ``screen_reacted`` when no frame ring is running to do it."""
    emit = getattr(ctx, "emit", None)
    if not callable(emit):
        return
    st = getattr(ctx, "state", None)
    turn_id = st.get("turn_id") if isinstance(st, dict) else None
    try:
        emit("screen_reacted", t=since + res.waited_ms / 1000.0, turn_id=turn_id, waited_ms=res.waited_ms,
             how=res.how, source="settle")
    except Exception:  # noqa: BLE001
        log.debug("screen_reacted emit failed", exc_info=True)
