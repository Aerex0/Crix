"""`incanta run`: the local voice loop.

    wake → chime → listen (VAD) → STT → agent.run_turn → streamed TTS
                    ↑                                         │
                    └──── follow-up window (no wake word) ◀───┘

* One mic loop owns the audio. Every 32 ms frame gets a VAD probability and
  goes to whatever the current state needs (wake engine, endpointer,
  barge-in detector). Heavy work (STT, TTS, wake models) runs in threads.
* Barge-in: speaking over Incanta stops playback instantly, calls
  ``agent.interrupt()`` and starts listening with the words already spoken.
* Sentence-level streaming: sentence N+1 is synthesized while N plays.
* Confirmations are spoken and answered by voice, racing the overlay/web UI
  through ``BROKER``.
* Dictation mode types what you say into the focused window.

Config:
    voice.followup_s         = 6.0    # listen without wake word after a reply (0 = off)
    voice.listen_timeout_s   = 7.0    # after the wake word, give up if nobody speaks
    voice.always_listening   = false  # every utterance is a command (headset use)
    voice.barge_in.mode      = "vad"  # vad | wake | off
    voice.barge_in.threshold = 0.7
    voice.barge_in.min_ms    = 280
    voice.barge_in.echo_margin = 2.5
    voice.dictation.idle_s   = 60     # leave dictation after this much silence
    voice.earcons.enabled    = true
    ui.server.enabled        = true   # embed the web dashboard (host/port: ui.host, ui.port)
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import re
import signal
import sys
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, AsyncIterator, Awaitable, Callable

import numpy as np

from incanta.core.confirm import BROKER, ConfirmBroker, parse_yes_no
from incanta.core.events import BUS, EventBus
from incanta.voice.audio import SAMPLE_RATE, AudioSink, FrameSource
from incanta.voice.bargein import BargeInDetector
from incanta.voice.chunker import SentenceChunker
from incanta.voice.dictation import START_RE, STOP_RE, DictationSession
from incanta.voice.earcons import earcon
from incanta.voice.vad import VAD, EndKind, EndpointConfig, Endpointer
from incanta.voice.wakeword import NoWake, WakeEngine, WakeHit, match_wake

log = logging.getLogger("incanta.voice.runtime")

CANCEL_RE = re.compile(r"^\W*(?:stop|cancel|never ?mind|shut up|be quiet|quiet|nothing|forget it)\W*$", re.I)


class State(str, Enum):
    IDLE = "idle"
    LISTENING = "listening"
    THINKING = "thinking"
    SPEAKING = "speaking"
    DICTATING = "dictating"


@dataclass
class RuntimeSettings:
    followup_s: float = 6.0
    listen_timeout_s: float = 7.0
    always_listening: bool = False
    barge_mode: str = "vad"
    barge_threshold: float = 0.7
    barge_min_ms: int = 280
    echo_margin: float = 2.5
    dictation_idle_s: float = 60.0
    earcons: bool = True
    tts: bool = True
    confirm_listen_s: float = 8.0

    @classmethod
    def from_config(cls) -> "RuntimeSettings":
        from incanta.config import get_config

        c = get_config()
        return cls(
            followup_s=float(c.get("voice.followup_s", 6.0)),
            listen_timeout_s=float(c.get("voice.listen_timeout_s", 7.0)),
            always_listening=bool(c.get("voice.always_listening", False)),
            barge_mode=str(c.get("voice.barge_in.mode", "vad")).lower(),
            barge_threshold=float(c.get("voice.barge_in.threshold", 0.7)),
            barge_min_ms=int(c.get("voice.barge_in.min_ms", 280)),
            echo_margin=float(c.get("voice.barge_in.echo_margin", 2.5)),
            dictation_idle_s=float(c.get("voice.dictation.idle_s", 60)),
            earcons=bool(c.get("voice.earcons.enabled", True)),
        )


def speakable_prompt(prompt: str) -> str:
    """'run_command(command='rm -rf x')' → 'run command: rm -rf x. Should I go ahead?'"""
    text = re.sub(r"^(\w+)\((.*)\)$", r"\1: \2", prompt.strip(), flags=re.S)
    text = re.sub(r"\b\w+=(['\"]?)", "", text).replace("'", "").replace('"', "")
    text = text.replace("_", " ").strip()
    return text if text.endswith("?") else f"{text.rstrip('.')}. Should I go ahead?"


async def voice_confirm(
    prompt: str,
    risk: int,
    *,
    speak: Callable[[str], Awaitable[None]],
    listen: Callable[[float], Awaitable[np.ndarray | None]],
    transcribe: Callable[[np.ndarray], str],
    broker: ConfirmBroker = BROKER,
    attempts: int = 2,
    listen_s: float = 8.0,
    broker_timeout: float = 60.0,
) -> bool:
    """Ask by voice and accept the first answer from voice or any UI surface."""

    async def by_voice() -> bool | None:
        await speak(speakable_prompt(prompt))
        for i in range(attempts):
            audio = await listen(listen_s)
            if audio is None:
                continue  # silence counts as an unclear answer
            text = await asyncio.to_thread(transcribe, audio)
            BUS.emit("transcript", text=text, final=True)
            answer = parse_yes_no(text)
            if answer is not None:
                return answer
            if i + 1 < attempts:
                await speak("Sorry, yes or no?")
        return False

    ui = asyncio.create_task(broker.wait(prompt, risk, timeout=broker_timeout))
    voice = asyncio.create_task(by_voice())
    try:
        done, _ = await asyncio.wait({ui, voice}, return_when=asyncio.FIRST_COMPLETED)
        if voice in done and voice.exception() is None and voice.result() is not None:
            result = bool(voice.result())
            broker.answer(result)  # dismisses the overlay/web prompt
            await asyncio.wait({ui}, timeout=1.0)
            return result
        return bool(await ui)
    finally:
        for t in (ui, voice):
            if not t.done():
                t.cancel()
        await asyncio.gather(ui, voice, return_exceptions=True)


class VoiceRuntime:
    """The state machine. Audio I/O, models and the agent are injected (tests use fakes)."""

    def __init__(
        self,
        *,
        mic: FrameSource | None,
        player: AudioSink | None,
        vad: VAD | None,
        stt: Any,
        tts: Any,
        agent_factory: Callable[[Any], Any],
        wake: WakeEngine | None = None,
        settings: RuntimeSettings | None = None,
        endpoint: EndpointConfig | None = None,
        bus: EventBus = BUS,
        broker: ConfirmBroker = BROKER,
        dictation: DictationSession | None = None,
        echo: Callable[[str, str], None] | None = None,
    ) -> None:
        self.mic, self.player, self.vad = mic, player, vad
        self.stt, self.tts = stt, tts
        self.wake = wake or NoWake()
        self.s = settings or RuntimeSettings()
        self.bus, self.broker = bus, broker
        self.endpoint_cfg = endpoint or EndpointConfig()
        self.endpointer = Endpointer(self.endpoint_cfg)
        self.barge = BargeInDetector(self.s.barge_threshold, self.s.barge_min_ms, self.s.echo_margin)
        self.dictation = dictation or DictationSession()
        self._echo = echo or _console_echo
        self.state = State.IDLE
        self.ctx = self._make_context()
        self.agent = agent_factory(self.ctx)

        self._purpose = "command"           # what the current LISTENING is for
        self._deadline: float | None = None  # give up listening if no speech by then
        self._hold = False                   # push-to-talk held: no auto end-pointing
        self._waiter: asyncio.Future[np.ndarray | None] | None = None
        self._turn: asyncio.Task | None = None
        self._dictation_q: asyncio.Queue[np.ndarray] = asyncio.Queue()
        self._dictation_task: asyncio.Task | None = None
        self._pending_dictation = False
        self._confirming = False
        self._running = False
        self._t_end_speech = 0.0
        self.latencies: list[dict[str, float]] = []

    # ------------------------------------------------------------ context
    def _make_context(self) -> Any:
        from incanta.core.context import ToolContext

        try:
            ctx = ToolContext.from_config(confirm_fn=self.confirm, say_fn=self.say, origin="voice")
        except Exception:  # noqa: BLE001  (no config dir etc.)
            ctx = ToolContext(confirm_fn=self.confirm, say_fn=self.say, origin="voice")
        ctx.state["runtime"] = self
        return ctx

    # -------------------------------------------------------------- state
    def _set_state(self, state: State, **extra: Any) -> None:
        if state is self.state and not extra:
            return
        self.state = state
        if state is State.DICTATING:
            self.bus.emit("state", state="listening", mode="dictation")
        else:
            self.bus.emit("state", state=state.value, **extra)

    def _chime(self, name: str) -> None:
        if self.s.earcons and self.player is not None:
            try:
                audio, rate = earcon(name, 0.25)
                self.player.play(audio, rate)
            except Exception:  # noqa: BLE001
                log.debug("earcon failed", exc_info=True)

    # ---------------------------------------------------------- listening
    def start_listening(self, purpose: str = "command", timeout: float | None = None, *,
                        seed: np.ndarray | None = None, hold: bool = False, chime: str | None = None) -> None:
        self._purpose = purpose
        self._hold = hold
        cfg = self.endpoint_cfg
        if hold:
            cfg = EndpointConfig(**{**cfg.__dict__, "silence_ms": 120_000, "max_speech_s": 120})
        self.endpointer = Endpointer(cfg)
        if seed is not None and seed.size:
            self.endpointer.seed(seed, in_speech=True)
        self._deadline = None if (timeout is None or timeout <= 0) else time.monotonic() + timeout
        if self.vad is not None:
            self.vad.reset()
        if chime:
            self._chime(chime)
        self._set_state(State.DICTATING if purpose == "dictation" else State.LISTENING)

    def _go_idle(self) -> None:
        self._purpose, self._hold, self._deadline = "command", False, None
        self.endpointer.reset()
        self.wake.reset()
        if self.s.always_listening:
            self.start_listening("command")
        else:
            self._set_state(State.IDLE)

    def on_frame(self, frame: np.ndarray, prob: float) -> None:
        """Route one mic frame. Synchronous and cheap; spawns tasks for heavy work."""
        st = self.state
        if st is State.IDLE:
            hit = self.wake.process(frame, prob)
            if hit is not None:
                self._on_wake(hit)
        elif st in (State.LISTENING, State.DICTATING):
            ev = self.endpointer.feed(frame, prob)
            if ev is not None and ev.kind is EndKind.START:
                self._deadline = None
                if self.player is not None and self.player.playing and self._purpose != "dictation":
                    self.player.stop()  # user talks over the confirm question / earcon
            elif ev is not None and ev.kind is EndKind.END and ev.audio is not None:
                self._on_utterance(ev.audio)
            elif self._deadline is not None and time.monotonic() > self._deadline and not self.endpointer.in_speech:
                self._on_listen_timeout()
        elif st in (State.THINKING, State.SPEAKING):
            self._check_barge_in(frame, prob)

    def _check_barge_in(self, frame: np.ndarray, prob: float) -> None:
        mode = self.s.barge_mode
        if mode == "off":
            return
        if mode == "wake":
            if self.wake.process(frame, prob) is not None:
                self.barge_in()
            return
        level = self.player.level if self.player is not None else 0.0
        if self.barge.feed(frame, prob, level):
            self.barge_in(self.barge.audio)

    def barge_in(self, seed: np.ndarray | None = None) -> None:
        """User spoke over Incanta: silence, interrupt the agent, listen."""
        log.info("barge-in")
        if self.player is not None:
            self.player.stop()
        self.barge.reset()
        if self._confirming:
            return  # the confirm flow is about to listen for the answer itself
        self.interrupt(go_idle=False)
        self.start_listening("command", self.s.listen_timeout_s, seed=seed)

    def _on_listen_timeout(self) -> None:
        if self._purpose == "confirm":
            self._resolve_waiter(None)
        elif self._purpose == "dictation":
            self.stop_dictation()
        else:
            self._go_idle()

    def _resolve_waiter(self, audio: np.ndarray | None) -> None:
        w, self._waiter = self._waiter, None
        self._set_state(State.THINKING)
        if w is not None and not w.done():
            w.set_result(audio)

    def _on_utterance(self, audio: np.ndarray) -> None:
        self._t_end_speech = time.perf_counter()
        if self._purpose == "confirm":
            self._resolve_waiter(audio)
        elif self._purpose == "dictation":
            self._dictation_q.put_nowait(audio)
            self.start_listening("dictation", self.s.dictation_idle_s)
        else:
            self.bus.emit("speech_end")
            self._set_state(State.THINKING)
            self._spawn_turn(self._turn_from_audio(audio))

    def _on_wake(self, hit: WakeHit) -> None:
        self.bus.emit("wake", name=hit.name, confidence=round(hit.confidence, 3))
        if hit.remainder and len(hit.remainder.split()) >= 2 and hit.audio is not None:
            # "hey incanta, open firefox" in one breath: no second round trip.
            self._t_end_speech = time.perf_counter()
            self.bus.emit("speech_end")
            self._set_state(State.THINKING)
            self._spawn_turn(self._turn_from_audio(hit.audio, strip_wake=True, fallback=hit.remainder))
        else:
            self.start_listening("command", self.s.listen_timeout_s, chime="wake")

    async def listen_once(self, timeout: float) -> np.ndarray | None:
        """Listen for one utterance (used by confirm). None on silence."""
        if self.mic is None:
            return None
        if self.player is not None:
            await self.player.wait_done()
        loop = asyncio.get_running_loop()
        self._waiter = loop.create_future()
        seed = self.barge.audio if self.barge.audio.size else None
        self.barge.reset()
        self.start_listening("confirm", timeout, seed=seed, chime="listen" if seed is None else None)
        try:
            return await self._waiter
        finally:
            self._waiter = None
            if self.state is State.LISTENING and self._purpose == "confirm":
                self._set_state(State.THINKING)

    # --------------------------------------------------------------- turns
    def _spawn_turn(self, coro: Awaitable[None]) -> None:
        if self._turn is not None and not self._turn.done():
            self._turn.cancel()
        self._turn = asyncio.ensure_future(coro)

    async def _turn_from_audio(self, audio: np.ndarray, *, strip_wake: bool = False, fallback: str = "") -> None:
        t0 = time.perf_counter()
        try:
            text = await asyncio.to_thread(self.stt.transcribe, audio)
        except Exception as exc:  # noqa: BLE001
            log.exception("STT failed")
            self.bus.emit("error", message=f"speech recognition failed: {exc}")
            self._chime("error")
            self._go_idle()
            return
        stt_ms = (time.perf_counter() - t0) * 1000
        if strip_wake:
            ok, rest = match_wake(text)
            text = rest if ok else (fallback or text)
        text = text.strip()
        if not text:
            self._go_idle()
            return
        await self.handle_text(text, stt_ms=stt_ms)

    async def handle_text(self, text: str, *, stt_ms: float = 0.0) -> None:
        self.bus.emit("transcript", text=text, final=True)
        self._echo("you", text)
        if CANCEL_RE.match(text):
            self._chime("stop")
            self._go_idle()
            return
        if START_RE.match(text):
            self.start_dictation()
            await self._speak_stream(_aiter(["Dictation on. Say stop dictation when you're done."]))
            self._after_turn()
            return
        self._set_state(State.THINKING)
        seen_final = False
        spoken: list[str] = []

        def on_reply(ev: Any) -> None:
            nonlocal seen_final
            if ev.data.get("final"):
                seen_final = True

        unsub = self.bus.subscribe(on_reply, {"reply"})
        ok = True
        try:
            await self._speak_stream(self.agent.run_turn(text), stt_ms=stt_ms, spoken=spoken)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            ok = False
            log.exception("turn failed")
            self.bus.emit("error", message=str(exc))
            self._chime("error")
            await self._speak_stream(_aiter(["Sorry, something went wrong."]))
        finally:
            unsub()
        if not seen_final and spoken:
            self.bus.emit("reply", text=" ".join(spoken), final=True)
        if ok:
            self._after_turn()
        else:
            self._go_idle()

    def _after_turn(self) -> None:
        if self._pending_dictation:
            self._pending_dictation = False
            self._enter_dictation()
        elif self.mic is not None and self.s.followup_s > 0:
            self.start_listening("command", self.s.followup_s)
        else:
            self._go_idle()

    async def _speak_stream(self, chunks: AsyncIterator[str], *, stt_ms: float = 0.0,
                            spoken: list[str] | None = None) -> None:
        """Agent text → sentences → TTS → player, synthesizing N+1 while N plays."""
        queue: asyncio.Queue[str | None] = asyncio.Queue()

        async def produce() -> None:
            chunker = SentenceChunker()
            try:
                async for chunk in chunks:
                    if not chunk:
                        continue
                    chunk = str(chunk)
                    if chunk.rstrip()[-1:] in ".!?…:":
                        chunk += " "
                    for s in chunker.push(chunk):
                        queue.put_nowait(s)
                for s in chunker.flush():
                    queue.put_nowait(s)
            finally:
                queue.put_nowait(None)

        producer = asyncio.create_task(produce())
        first = True
        try:
            while (sentence := await queue.get()) is not None:
                if spoken is not None:
                    spoken.append(sentence)
                self._echo("incanta", sentence)
                if not self.s.tts or self.player is None:
                    continue
                audio, rate = await asyncio.to_thread(self.tts.synthesize, sentence)
                if first:
                    first = False
                    self.barge.new_playback()
                    self.bus.emit("tts_started")
                    self._set_state(State.SPEAKING)
                    if self._t_end_speech:
                        total = (time.perf_counter() - self._t_end_speech) * 1000
                        self.latencies.append({"stt_ms": stt_ms, "first_audio_ms": total})
                        log.info("latency: stt %.0f ms, end of speech → first audio %.0f ms", stt_ms, total)
                        self._t_end_speech = 0.0
                self.player.play(audio, rate)
            await producer  # surface agent errors
            if self.player is not None and self.s.tts:
                await self.player.wait_done()
        finally:
            if not producer.done():
                producer.cancel()
                await asyncio.gather(producer, return_exceptions=True)

    # ----------------------------------------------------- tool callbacks
    async def say(self, text: str) -> None:
        """Progress narration from tools (``ctx.say``)."""
        self._echo("incanta", text)
        if self.s.tts and self.player is not None:
            audio, rate = await asyncio.to_thread(self.tts.synthesize, text)
            self.player.play(audio, rate)

    async def _say_and_wait(self, text: str) -> None:
        self._echo("incanta", text)
        if self.s.tts and self.player is not None:
            audio, rate = await asyncio.to_thread(self.tts.synthesize, text)
            self.barge.new_playback()
            self._set_state(State.SPEAKING)
            self.player.play(audio, rate)
            await self.player.wait_done()
            self._set_state(State.THINKING)

    async def confirm(self, prompt: str, risk: int) -> bool:
        if self.mic is None:
            return await self._text_confirm(prompt, risk)
        self._confirming = True
        try:
            return await voice_confirm(
                prompt, risk, speak=self._say_and_wait, listen=self.listen_once,
                transcribe=self.stt.transcribe, broker=self.broker, listen_s=self.s.confirm_listen_s,
            )
        finally:
            self._confirming = False

    async def _text_confirm(self, prompt: str, risk: int) -> bool:
        async def ask() -> bool | None:
            line = await asyncio.to_thread(input, f"  ? {speakable_prompt(prompt)} [y/N] ")
            return parse_yes_no(line) or line.strip().lower() in ("y",)

        if self.s.tts and self.player is not None:
            await self.say(speakable_prompt(prompt))
        ui = asyncio.create_task(self.broker.wait(prompt, risk))
        typed = asyncio.create_task(ask())
        done, _ = await asyncio.wait({ui, typed}, return_when=asyncio.FIRST_COMPLETED)
        if typed in done:
            result = bool(typed.result())
            self.broker.answer(result)
            await asyncio.wait({ui}, timeout=1.0)
            return result
        typed.cancel()  # the stdin read thread finishes on the next Enter
        return bool(ui.result())

    # ------------------------------------------------------------ dictation
    @property
    def is_dictating(self) -> bool:
        return self.state is State.DICTATING or self._pending_dictation

    def start_dictation(self) -> str:
        """Hook for the dictation tool: starts once the current reply is spoken."""
        if self.mic is None:
            return "Dictation needs the microphone (not available in text mode)."
        if self._turn is not None and not self._turn.done() and asyncio.current_task() is not None:
            self._pending_dictation = True
        else:
            self._enter_dictation()
        return "Dictation on. Say 'stop dictation' when you're done."

    def _enter_dictation(self) -> None:
        self.dictation.history.clear()
        self.dictation.at_line_start = True
        if self._dictation_task is None or self._dictation_task.done():
            self._dictation_task = asyncio.ensure_future(self._dictation_worker())
        self.start_listening("dictation", self.s.dictation_idle_s, chime="listen")

    def stop_dictation(self) -> str:
        self._pending_dictation = False
        if self.state is State.DICTATING:
            self._chime("done")
            self._go_idle()
        return "Dictation off."

    async def _dictation_worker(self) -> None:
        while True:
            audio = await self._dictation_q.get()
            text = (await asyncio.to_thread(self.stt.transcribe, audio)).strip()
            if not text:
                continue
            self.bus.emit("transcript", text=text, final=True, mode="dictation")
            self._echo("dictate", text)
            if STOP_RE.search(text) and self.state is not State.DICTATING:
                continue
            try:
                keep = await asyncio.to_thread(self.dictation.apply, text)
            except Exception as exc:  # noqa: BLE001
                log.warning("typing failed: %s", exc)
                self.bus.emit("error", message=f"dictation typing failed: {exc}")
                keep = False
            if not keep:
                self.stop_dictation()

    # ------------------------------------------------------- control/PTT
    def interrupt(self, *, go_idle: bool = True) -> None:
        """Stop speaking and thinking (UI button, `incanta ptt cancel`, barge-in)."""
        if self.player is not None:
            self.player.stop()
        try:
            self.agent.interrupt()
        except Exception:  # noqa: BLE001
            log.debug("agent.interrupt failed", exc_info=True)
        if self._turn is not None and not self._turn.done():
            self._turn.cancel()
        if self._waiter is not None:
            self._resolve_waiter(None)
        if go_idle:
            self._go_idle()

    async def submit(self, text: str) -> None:
        """Typed text from the web UI / phone: run it like a spoken turn."""
        self.interrupt(go_idle=False)
        self._set_state(State.THINKING)
        self._spawn_turn(self.handle_text(text))

    def _finish_listening_now(self) -> None:
        ev = self.endpointer.flush()
        audio = ev.audio if ev is not None else None
        if audio is None or audio.size < SAMPLE_RATE // 5:
            self._go_idle()
            return
        self._on_utterance(audio)

    async def control(self, cmd: str) -> str:
        """Unix-socket / signal commands (see incanta.voice.ptt)."""
        st = self.state
        if cmd == "status":
            return st.value
        if cmd == "cancel":
            if st is State.DICTATING:
                self.stop_dictation()
            self.interrupt()
            return "idle"
        if cmd == "dictate":
            return self.stop_dictation() if self.is_dictating else self.start_dictation()
        if self.mic is None:
            return "no microphone in text mode"
        if cmd in ("toggle", "start"):
            hold = cmd == "start"
            if st is State.IDLE:
                self.start_listening("command", None if hold else self.s.listen_timeout_s, hold=hold, chime="wake")
            elif st is State.LISTENING:
                if hold:
                    self._hold = True
                    return "listening"
                self._finish_listening_now()
            elif st is State.DICTATING:
                self.stop_dictation()
            else:
                self.interrupt(go_idle=False)
                self.start_listening("command", None if hold else self.s.listen_timeout_s, hold=hold, chime="wake")
            return self.state.value
        if cmd == "stop":
            if st is State.LISTENING and self._purpose == "command":
                self._finish_listening_now()
            return self.state.value
        return f"unknown command {cmd}"

    # ---------------------------------------------------------------- run
    async def run_audio(self) -> None:
        """The mic loop. Returns when ``stop()`` is called."""
        assert self.mic is not None and self.vad is not None
        self._running = True
        if self.state is State.IDLE:
            self._go_idle()  # enters always-listening mode if configured
        while self._running:
            frame = await self.mic.read()
            prob = self.vad.prob(frame)
            try:
                self.on_frame(frame, prob)
            except Exception:  # noqa: BLE001
                log.exception("frame handling failed")

    def stop(self) -> None:
        self._running = False
        self.interrupt(go_idle=False)
        if self._dictation_task is not None:
            self._dictation_task.cancel()
        self.wake.close()


async def _aiter(items: list[str]) -> AsyncIterator[str]:
    for item in items:
        yield item


def _console_echo(role: str, text: str) -> None:
    colors = {"you": "\033[36m", "incanta": "\033[35m", "dictate": "\033[33m"}
    if sys.stdout.isatty():
        print(f"{colors.get(role, '')}{role:>7}\033[0m  {text}", flush=True)
    else:
        print(f"{role}: {text}", flush=True)


# =================================================================== CLI
def _parse(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="incanta run", description="Talk to your computer.")
    p.add_argument("--text", action="store_true", help="type instead of talking (replies are still spoken)")
    p.add_argument("--no-tts", action="store_true", help="print replies instead of speaking them")
    p.add_argument("--wake", default=None, help="wake word engine: auto | livekit | transcript | none")
    p.add_argument("--no-ui", action="store_true", help="don't start the web dashboard")
    p.add_argument("--list-devices", action="store_true", help="list audio devices and exit")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


def _make_agent(ctx: Any) -> Any:
    try:
        import incanta.tools

        incanta.tools.load_all()
    except Exception:  # noqa: BLE001
        log.warning("tool loading failed", exc_info=True)
    from incanta.brain.agent import IncantaAgent

    return IncantaAgent(ctx)


async def _start_ui(rt: VoiceRuntime) -> Any:
    from incanta.config import get_config

    cfg = get_config()
    if not bool(cfg.get("ui.server.enabled", True)):
        return None
    try:
        from incanta.ui.server import start

        host = str(cfg.get("ui.host", cfg.get("ui.server.host", "127.0.0.1")))
        port = int(cfg.get("ui.port", cfg.get("ui.server.port", 7777)))
        runner = await start(submit=rt.submit, interrupt=rt.interrupt, host=host, port=port)
        print(f"  dashboard  http://{host}:{port}/", flush=True)
        return runner
    except Exception as exc:  # noqa: BLE001
        log.warning("web dashboard not started: %s", exc)
        return None


async def _start_background(rt: VoiceRuntime) -> list[Any]:
    """Start reminders/watchers, routines and MCP servers. Each is optional."""
    handles: list[Any] = []
    try:
        from incanta.watchers import start_watchers

        handles.append(await start_watchers(announce=rt.say))
    except Exception as exc:  # noqa: BLE001
        log.warning("watchers not started: %s", exc)
    try:
        from incanta.skills import start_routines

        handles.append(start_routines(run_prompt=rt.submit))
    except Exception as exc:  # noqa: BLE001
        log.warning("routines not started: %s", exc)
    try:
        from incanta.integrations import mcp_client

        status = await mcp_client.start_all()
        if status:
            log.info("MCP servers: %s", status)
        handles.append(mcp_client)
    except Exception as exc:  # noqa: BLE001
        log.warning("MCP servers not started: %s", exc)
    return handles


async def _stop_background(handles: list[Any]) -> None:
    for h in handles:
        try:
            if hasattr(h, "stop_all"):
                await h.stop_all()
            elif isinstance(h, asyncio.Task):
                h.cancel()
            elif hasattr(h, "stop"):
                res = h.stop()
                if asyncio.iscoroutine(res):
                    await res
        except Exception:  # noqa: BLE001
            log.debug("background stop failed", exc_info=True)


async def _load_models(args: argparse.Namespace) -> dict[str, Any]:
    """Load everything in parallel threads; the slowest model sets startup time."""
    from incanta.voice import stt as stt_mod
    from incanta.voice import tts as tts_mod
    from incanta.voice.vad import get_vad
    from incanta.voice.wakeword import get_wake_engine

    async def load_tts() -> Any:
        if args.no_tts:
            return None
        t = tts_mod.get_tts()
        await asyncio.to_thread(t.load)
        await asyncio.to_thread(t.synthesize, "Ready.")  # warm-up: first ONNX run is slow
        return t

    async def load_stt() -> Any:
        return None if args.text else await asyncio.to_thread(stt_mod.get_stt)

    async def load_vad() -> Any:
        return None if args.text else await asyncio.to_thread(get_vad)

    t0 = time.perf_counter()
    tts, stt, vad = await asyncio.gather(load_tts(), load_stt(), load_vad())
    wake = None
    if not args.text:
        wake = await asyncio.to_thread(get_wake_engine, args.wake)
    log.info("models loaded in %.1fs", time.perf_counter() - t0)
    return {"tts": tts, "stt": stt, "vad": vad, "wake": wake}


async def _amain(args: argparse.Namespace) -> int:
    from incanta.voice.audio import MicStream, Player
    from incanta.voice.ptt import serve

    print("Incanta is waking up…", flush=True)
    m = await _load_models(args)
    settings = RuntimeSettings.from_config()
    settings.tts = not args.no_tts
    player = None if args.no_tts else Player.from_config()
    mic = None if args.text else MicStream.from_config()
    rt = VoiceRuntime(
        mic=mic, player=player, vad=m["vad"], stt=m["stt"], tts=m["tts"], wake=m["wake"],
        agent_factory=_make_agent, settings=settings, endpoint=EndpointConfig.from_config(),
    )
    from incanta.core.clock import install as install_clock

    install_clock(rt.bus, origin="voice")
    ui = None if args.no_ui else await _start_ui(rt)
    background = await _start_background(rt)
    loop = asyncio.get_running_loop()
    server = None
    try:
        server = await serve(rt.control)
    except Exception as exc:  # noqa: BLE001
        log.warning("push-to-talk socket unavailable: %s", exc)
    for sig, cmd in ((signal.SIGUSR1, "toggle"), (signal.SIGUSR2, "cancel")):
        try:
            loop.add_signal_handler(sig, lambda c=cmd: asyncio.ensure_future(rt.control(c)))
        except (NotImplementedError, RuntimeError):
            pass
    try:
        if mic is None:
            print("Type to Incanta (Ctrl-D to quit).", flush=True)
            while True:
                try:
                    line = await asyncio.to_thread(input, "› ")
                except EOFError:
                    break
                if line.strip():
                    await rt.handle_text(line.strip())
        else:
            await mic.start()
            wake_name = getattr(rt.wake, "name", "none")
            hint = {"none": "push-to-talk: `incanta ptt`"}.get(wake_name, 'say "Hey Incanta"')
            print(f"Ready — {hint} (wake engine: {wake_name}).", flush=True)
            await rt.run_audio()
    finally:
        rt.stop()
        if mic is not None:
            await mic.stop()
        if player is not None:
            player.close()
        if server is not None:
            server.close()
        await _stop_background(background)
        if ui is not None:
            await ui.cleanup()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parse(list(sys.argv[1:] if argv is None else argv))
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname).1s %(name)s: %(message)s", datefmt="%H:%M:%S")
    if args.list_devices:
        import sounddevice as sd

        print(sd.query_devices())
        return 0
    try:
        return asyncio.run(_amain(args))
    except KeyboardInterrupt:
        return 0
    except ImportError as exc:
        print(f"incanta run: missing dependency ({exc}). Install with `uv sync --extra voice`.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
