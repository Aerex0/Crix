"""Early transcription: run speech-to-text in the pause, not after the hangover.

The endpointer only closes an utterance after ``voice.vad.silence_ms`` of
trailing silence (500 ms by default) so that a breath between two words does
not cut a sentence in half. Waiting that long and *then* starting Whisper puts
the whole transcription on top of the hangover.

``EarlyTranscriber`` watches the same frames. Once the speaker has been quiet
for ``pause_ms`` it transcribes what was said so far, in a worker thread, while
the hangover keeps running. If the utterance then closes with nothing but
quiet after that snapshot, the transcript is already there (or nearly) and is
used as is. If the speaker goes on, the snapshot is stale and is thrown away;
the full recording is transcribed the usual way.

"Went on" is judged more strictly than "speech started": after the snapshot,
any frame more than ``after_margin_db`` above the learned room floor (or above
``after_min_db``) invalidates it, even when the VAD calls it silence. A soft
last word ("...and close it", trailing off over a fan) is below the voice
threshold but is still part of the request, so only room-level quiet keeps the
early transcript. The pause itself is timed on that same strict quiet.

It is the same STT object on the same audio (the endpointer trims trailing
silence identically), so the transcript goes through the same cleaning. Only
the moment the work starts moves.

``early_route`` is the second half of the saving: if the early transcript is a
whole-utterance, reversible fast-path command ("volume up", "pause"), the
runtime can act on it right away instead of waiting out the hangover at all.

Config:
    voice.early.enabled   = "auto"  # auto (on for local STT) | on | off
    voice.early.pause_ms  = 200
    voice.early.after_margin_db = 6.0
    voice.early.fast_path = true    # act on safe router hits before the hangover ends
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import numpy as np

from incanta.voice.audio import SAMPLE_RATE, rms

log = logging.getLogger("incanta.voice.early")

MODES = ("auto", "on", "off")

# Router tools that may run before the utterance is formally over. All are
# instant and trivially undone by the next command; nothing that opens,
# closes, deletes, types or locks.
EARLY_SAFE_TOOLS = frozenset({
    "change_volume", "set_volume", "mute",
    "change_brightness", "set_brightness",
    "media_control", "switch_workspace",
    "get_time", "get_battery",
})

# A transcript ending in one of these is mid-sentence even if a rule matched.
_DANGLING = re.compile(
    r"\b(?:and|then|but|or|so|to|by|the|a|an|of|with|in|on|at|for|if|unless|except|until|"
    r"before|after|when|because|not|no|don't|dont|wait|actually|um|uh|like)\W*$",
    re.I,
)


def check_mode(value: Any) -> str:
    """Normalise ``voice.early.enabled`` (bools are accepted too)."""
    if isinstance(value, bool):
        return "on" if value else "off"
    mode = str(value if value is not None else "auto").strip().lower()
    if mode in ("true", "yes", "1"):
        return "on"
    if mode in ("false", "no", "0"):
        return "off"
    if mode not in MODES:
        raise ValueError(f"voice.early.enabled must be one of {', '.join(MODES)} (got {value!r})")
    return mode


def stt_is_local(stt: Any) -> bool:
    """True when a discarded early run costs only local compute (no API call)."""
    name = str(getattr(stt, "name", "") or "")
    return name not in ("openai-compatible",) and not hasattr(stt, "url")


def early_enabled(stt: Any, mode: Any = "auto") -> bool:
    """Whether to transcribe early with ``stt``. ``auto`` means local engines only:
    a cloud engine would bill (and rate-limit) the discarded runs."""
    m = check_mode(mode)
    if m == "off" or stt is None:
        return False
    return m == "on" or stt_is_local(stt)


def _db(frame: np.ndarray) -> float:
    return 20.0 * math.log10(rms(frame) + 1e-9)


@dataclass
class EarlyStats:
    started: int = 0     # early runs begun
    used: int = 0        # ... whose transcript became the answer
    discarded: int = 0   # ... thrown away because the speaker went on
    wait_ms: float = 0.0  # last use: how long the end of the utterance still waited


@dataclass
class EarlyTranscriber:
    """Watches one utterance and transcribes it in the first real pause.

    ``feed(frame, prob, snapshot)`` for every frame while listening, where
    ``snapshot()`` returns the utterance so far (or None before speech).
    ``await take()`` when the utterance ends: the transcript, or None when the
    caller must transcribe the full recording itself.
    """

    transcribe: Callable[[np.ndarray], str]
    pause_ms: int = 200
    vad_threshold: float = 0.5
    margin_db: float = 12.0        # this far above the floor is voice
    min_db: float = -45.0          # absolute floor for voice
    after_margin_db: float = 6.0   # quiet is at most this far above the floor ...
    after_min_db: float = -55.0    # ... or at most this loud
    min_audio_ms: int = 250        # never bother with less than this
    noise_db: float = -60.0
    on_ready: Callable[[str], None] | None = None
    stats: EarlyStats = field(default_factory=EarlyStats)

    _heard: bool = False
    _silent: int = 0               # samples of strict quiet since the last sound
    _valid: bool = False           # only quiet arrived after the snapshot
    _task: asyncio.Task[str] | None = None
    _started_at: float = 0.0

    # ------------------------------------------------------------ levels
    def _level(self, frame: np.ndarray, prob: float) -> str:
        """``voice``, ``sound`` (under the voice bar, above the room) or ``quiet``."""
        db = _db(frame)
        if prob >= self.vad_threshold or db > max(self.min_db, self.noise_db + self.margin_db):
            return "voice"
        sound = db > max(self.after_min_db, self.noise_db + self.after_margin_db)
        # Before any voice the floor follows the room freely (a fan that was
        # already running); afterwards only quiet moves it, so a soft last
        # word cannot raise the floor over itself.
        if not self._heard or not sound:
            self.noise_db = 0.9 * self.noise_db + 0.1 * db
        return "sound" if sound else "quiet"

    # -------------------------------------------------------------- feed
    def feed(self, frame: np.ndarray, prob: float, snapshot: Callable[[], np.ndarray | None]) -> bool:
        """Account for one frame; True when this frame started an early run."""
        level = self._level(frame, prob)
        if level == "quiet" or (level == "sound" and not self._heard):
            self._silent += frame.size
        else:
            if level == "voice":
                self._heard = True
            self._silent = 0
            if self._valid:
                # They went on, maybe softly: the snapshot is incomplete.
                self._valid = False
                self.stats.discarded += 1
        if (
            self._heard
            and not self._valid
            and self._silent * 1000 >= self.pause_ms * SAMPLE_RATE
            and (self._task is None or self._task.done())
        ):
            audio = snapshot()
            if audio is not None and audio.size * 1000 >= self.min_audio_ms * SAMPLE_RATE:
                return self._start(audio)
        return False

    def _start(self, audio: np.ndarray) -> bool:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False  # no loop: the caller transcribes at the end as before
        self._valid = True
        self.stats.started += 1
        self._started_at = time.perf_counter()
        task = loop.create_task(asyncio.to_thread(self.transcribe, audio))
        self._task = task
        task.add_done_callback(self._done)
        return True

    def _done(self, task: asyncio.Task[str]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.debug("early transcription failed: %s", exc)
            return
        if task is self._task and self._valid and self.on_ready is not None:
            text = (task.result() or "").strip()
            if text:
                try:
                    self.on_ready(text)
                except Exception:  # noqa: BLE001
                    log.exception("early transcript handler failed")

    # ------------------------------------------------------------ result
    @property
    def pending(self) -> bool:
        """A valid early run exists (finished or not)."""
        return self._task is not None and self._valid

    @property
    def ready_text(self) -> str | None:
        """The early transcript if it is valid and already finished."""
        t = self._task
        if t is None or not self._valid or not t.done() or t.cancelled() or t.exception() is not None:
            return None
        return (t.result() or "").strip() or None

    async def take(self) -> str | None:
        """The early transcript when it covers everything said, else None.

        None also when the early run failed: the caller then transcribes the
        whole recording, which reports any error the usual way."""
        task, valid = self._task, self._valid
        self._task, self._valid = None, False
        if task is None:
            return None
        if not valid:
            # A thread cannot be interrupted; let it finish in the background.
            task.add_done_callback(_swallow)
            return None
        t0 = time.perf_counter()
        try:
            text = await task
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            return None
        text = (text or "").strip()
        if not text:
            return None
        self.stats.used += 1
        self.stats.wait_ms = (time.perf_counter() - t0) * 1000
        return text

    def cancel(self) -> None:
        """Drop any early run (the recording was discarded)."""
        task, self._task, self._valid = self._task, None, False
        if task is not None:
            task.add_done_callback(_swallow)


def _swallow(task: asyncio.Task[Any]) -> None:
    if not task.cancelled():
        task.exception()  # retrieved: no "never retrieved" warning


def early_route(text: str, match: Callable[[str], Any]) -> Any | None:
    """A router hit safe to run before the utterance has formally ended, else None.

    Only whole-utterance anchored hits (the router never matches prefixes) on
    reversible tools, and never a transcript that ends mid-phrase: "delete"
    could become "delete nothing", "volume up and" is going somewhere. Stop
    and cancel always qualify: stopping sooner is never worse."""
    text = (text or "").strip()
    if not text or text.endswith((",", "-", "…", "...")) or _DANGLING.search(text):
        return None
    try:
        hit = match(text)
    except Exception:  # noqa: BLE001
        log.debug("router match failed on early transcript", exc_info=True)
        return None
    if hit is None:
        return None
    if getattr(hit, "interrupt", False):
        return hit
    return hit if getattr(hit, "tool", None) in EARLY_SAFE_TOOLS else None
