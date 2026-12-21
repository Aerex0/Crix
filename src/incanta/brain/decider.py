"""The decider: small, fast yes/no and pick-one judgments.

The main agent is the wrong tool for questions like "was that sentence meant
for me?" or "did that step finish?": a full tool-calling turn costs seconds
and a big prompt. These questions need one bit (or one option) back, now.

``Decider.ask(question)`` always computes an offline heuristic verdict first.
If a model backend is configured and the heuristic is not already sure, the
model gets ``decider.timeout_ms`` to do better; on a timeout, an error or a
garbled answer the heuristic verdict stands. The heuristics are the floor,
never the model: a model can only replace a verdict it is more confident
about, and for "does the user want to stop?" a heuristic yes always wins
(stopping is the safe direction).

Backends:
  heuristic   offline rules, no network (default)
  ollama      a small local model through Ollama's /api/chat with a JSON schema
  llm         any configured provider (``brain.llm``) asked for a JSON object

Config:
    [decider]
    backend = "heuristic"        # heuristic | ollama | llm
    timeout_ms = 400             # model budget; the heuristic answers after that
    trust_heuristics_above = 0.9 # skip the model when the rules are this sure
    ollama_url = "http://127.0.0.1:11434"
    ollama_model = "qwen2.5:0.5b"
    llm_role = "fast"            # which [llm.*] role the llm backend uses
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Any, Callable, Protocol

log = logging.getLogger("incanta.brain.decider")

YES_NO = "yes_no"
CHOICE = "choice"


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Question:
    """One judgment. ``name`` selects the heuristic; ``prompt`` is what a model reads."""

    name: str
    prompt: str
    text: str = ""
    kind: str = YES_NO
    options: tuple[str, ...] = ()
    context: dict[str, Any] = field(default_factory=dict, hash=False, compare=False)


@dataclass
class Verdict:
    answer: bool | str | None
    confidence: float          # 0..1: how sure the backend is about ``answer``
    backend: str = "heuristic"
    reason: str = ""
    latency_ms: float = 0.0

    @property
    def yes(self) -> bool:
        return self.answer is True


class Backend(Protocol):
    name: str

    async def judge(self, q: Question) -> Verdict | None: ...


# ---------------------------------------------------------------------------
# Heuristics
# ---------------------------------------------------------------------------

_WAKE_NAMES = ("incanta",)

STOP_RE = re.compile(
    r"^\W*(?:(?:no,?\s+)?(?:stop|cancel|abort|halt)(?:\s+(?:it|that|this|now|talking|everything|please|right now))*"
    r"|never ?mind|forget it|shut up|be quiet|quiet|enough|that'?s enough|hold on|hang on|wait(?: a (?:sec|second|moment|minute))?"
    r"|no no(?: no)*|don'?t(?: do (?:it|that))?|leave it)\W*$",
    re.I,
)

_IMPERATIVE = re.compile(
    r"^(?:please\s+)?(?:open|close|launch|start|run|quit|kill|play|pause|resume|skip|next|previous|stop|show|hide|find|"
    r"search|look|go|switch|move|resize|maximi[sz]e|minimi[sz]e|fullscreen|scroll|click|press|type|write|read|copy|paste|"
    r"select|delete|remove|rename|save|send|reply|forward|set|turn|make|change|increase|decrease|raise|lower|mute|unmute|"
    r"lock|take|grab|record|remind|schedule|create|add|put|tell|give|check|install|update|download|upload|share|connect|"
    r"disconnect|enable|disable|toggle|zoom|undo|redo|focus|dim|brighten|translate|summari[sz]e|explain|define|calculate|"
    r"dictate|call|text|email|message|bring|navigate|reload|refresh|print|empty|clear|list|count|sort|fix|try)\b",
    re.I,
)
_POLITE = re.compile(r"^(?:(?:hey|ok|okay)\s+)?(?:can|could|would|will) you\b|^please\b|^i (?:want|need|'d like) (?:you )?to\b|^let'?s\b", re.I)
_QUESTION = re.compile(
    r"^(?:what|what's|whats|when|where|which|who|whose|why|how|is|are|was|were|do|does|did|can|could|should|will|would|"
    r"have|has|any)\b",
    re.I,
)
_FOLLOWUP = re.compile(
    r"^(?:again|more|less|a (?:little|bit|lot|tad) (?:more|less|louder|quieter|higher|lower|further)|"
    r"(?:no,?\s+)?the other one|not that one|the (?:first|second|third|next|last|other) one|undo(?: that)?|"
    r"yes|yeah|yep|yup|sure,? (?:go ahead|do it)|go ahead|do it|nope|no|"
    r"and\b|also\b|then\b|now\b|actually\b|instead\b|but\b|by\b|to\b|one more\b|keep going|further|louder|quieter)",
    re.I,
)
_FILLER = re.compile(
    r"^(?:yeah|yes|yep|uh[- ]?huh|mm+[- ]?hmm+|hmm+|um+|uh+|okay|ok|right|sure|cool|nice|great|lol|haha+|ha|wow|oh|ah|"
    r"alright|all right|i see|got it|fine|good|whatever)\W*$",
    re.I,
)
_THANKS = re.compile(r"^(?:thanks|thank you|cheers|perfect|awesome|great,? thanks)\b", re.I)
_OTHER_LISTENER = re.compile(
    r"\b(?:mom|mum|dad|honey|babe|baby|bro|dude|sweetie|darling|guys)\b|^(?:hello|hi|hey)\??$|"
    r"\b(?:on my way|be right there|talk (?:to you )?later|call you back|i'?ll be there|see you)\b|"
    r"\b(?:he|she|they) (?:said|says|told|was|is|were|are)\b",
    re.I,
)
_NARRATIVE = re.compile(r"^(?:i was|i'?m gonna|i think (?:he|she|they)|we were|so (?:he|she|they)|and then (?:he|she|they))\b", re.I)
_ERROR_WORDS = re.compile(
    r"\b(?:error|failed|failure|couldn'?t|could not|can'?t|cannot|not found|denied|refused|invalid|timed? ?out|unable|"
    r"no such|missing|crash(?:ed)?)\b",
    re.I,
)
_STALE_WORDS = re.compile(
    r"\b(?:dialog|popup|pop-up|modal|alert|error|sign ?in|log ?in|login|password|captcha|verify|verification|permission|"
    r"not found|404|crash(?:ed)?|closed|different (?:window|app|page)|unexpected|update available|cookies?)\b",
    re.I,
)
_ORDINALS = {"first": 0, "second": 1, "third": 2, "fourth": 3, "fifth": 4, "last": -1}


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


def _strip_wake(text: str) -> str:
    t = text.strip()
    for name in _WAKE_NAMES:
        t = re.sub(rf"^\W*(?:hey|hi|ok|okay|yo)?\W*{name}\W*", "", t, flags=re.I)
    return t.strip()


class Heuristics:
    """Offline rules. Instant, deterministic, and deliberately modest about certainty."""

    name = "heuristic"

    def __init__(self, match: Callable[[str], Any] | None = None) -> None:
        # ``match`` is the router's matcher; injected so tests (and runtimes with
        # their own registry) do not depend on which tools are loaded.
        self._match = match

    def judge(self, q: Question) -> Verdict:
        fn = getattr(self, f"_{q.name}", None)
        if q.kind == CHOICE:
            return self._pick(q)
        if fn is None:
            return Verdict(False, 0.5, self.name, "no rule for this question")
        return fn(q)

    # -- addressed: was this speech meant for Incanta? ------------------------
    def _router_hit(self, text: str) -> bool:
        match = self._match
        if match is None:
            try:
                from incanta.brain.router import match as router_match
            except Exception:  # noqa: BLE001
                return False
            match = router_match
        try:
            return match(text) is not None
        except Exception:  # noqa: BLE001
            return False

    def _addressed(self, q: Question) -> Verdict:
        raw = q.text.strip()
        ctx = q.context
        if not raw:
            return Verdict(False, 0.99, self.name, "nothing said")
        low = raw.lower()
        if any(n in low for n in _WAKE_NAMES):
            return Verdict(True, 0.97, self.name, "said my name")
        text = _strip_wake(raw)
        words = _words(text)
        last_reply = str(ctx.get("last_reply") or "")
        since = float(ctx.get("since_reply_s", 99.0))
        if STOP_RE.match(text):
            return Verdict(True, 0.95, self.name, "stop request")
        if self._router_hit(text):
            return Verdict(True, 0.95, self.name, "known command")
        if _OTHER_LISTENER.search(text):
            return Verdict(False, 0.8, self.name, "talking to someone else")
        if _FILLER.match(text):
            if last_reply.rstrip().endswith("?"):
                return Verdict(True, 0.8, self.name, "answering my question")
            return Verdict(False, 0.7, self.name, "filler")
        if _THANKS.match(text):
            return Verdict(True, 0.75, self.name, "thanks")
        if _FOLLOWUP.match(text):
            return Verdict(True, 0.85 if since < 4 else 0.7, self.name, "follow-up")
        if _IMPERATIVE.match(text) or _POLITE.match(text):
            return Verdict(True, 0.85, self.name, "instruction")
        if _NARRATIVE.match(text):
            return Verdict(False, 0.65, self.name, "narrative")
        if _QUESTION.match(text) and len(words) <= 16:
            return Verdict(True, 0.72 if text.endswith("?") else 0.65, self.name, "question")
        if len(words) > 20:
            return Verdict(False, 0.65, self.name, "long and not an instruction")
        if len(words) <= 6 and since < 3:
            return Verdict(True, 0.6, self.name, "short and right after my reply")
        return Verdict(False, 0.55, self.name, "no sign it was for me")

    # -- wants_stop ------------------------------------------------------------
    def _wants_stop(self, q: Question) -> Verdict:
        text = _strip_wake(q.text)
        if STOP_RE.match(text):
            return Verdict(True, 0.95, self.name, "stop phrase")
        if re.match(r"^\W*(?:stop|cancel)\b", text, re.I):
            # "stop the music" is a media command, "cancel the download" a task.
            return Verdict(False, 0.6, self.name, "stop with an object")
        return Verdict(False, 0.9, self.name, "no stop phrase")

    # -- step_done -------------------------------------------------------------
    def _step_done(self, q: Question) -> Verdict:
        step = str(q.context.get("step", ""))
        obs = q.text
        if not obs.strip():
            return Verdict(False, 0.6, self.name, "nothing observed")
        if _ERROR_WORDS.search(obs):
            return Verdict(False, 0.8, self.name, "observation reports a failure")
        want = {w for w in _words(step) if len(w) > 3}
        have = set(_words(obs))
        if want and len(want & have) / len(want) >= 0.5:
            return Verdict(True, 0.65, self.name, "observation mentions the step")
        return Verdict(False, 0.5, self.name, "no evidence either way")

    # -- plan_stale ------------------------------------------------------------
    def _plan_stale(self, q: Question) -> Verdict:
        change = q.text.strip()
        if not change:
            return Verdict(False, 0.9, self.name, "nothing changed")
        if _STALE_WORDS.search(change):
            return Verdict(True, 0.75, self.name, "unexpected screen state")
        return Verdict(False, 0.55, self.name, "change looks ordinary")

    # -- pick ------------------------------------------------------------------
    def _pick(self, q: Question) -> Verdict:
        opts = list(q.options)
        if not opts:
            return Verdict(None, 0.0, self.name, "no options")
        words = set(_words(q.text))
        for word, idx in _ORDINALS.items():
            if word in words and idx < len(opts):
                return Verdict(opts[idx], 0.8, self.name, f"ordinal {word}")
        scores = [len(words & set(_words(o))) for o in opts]
        best = max(range(len(opts)), key=lambda i: scores[i])
        if scores[best] == 0:
            return Verdict(opts[0], 1.0 / len(opts), self.name, "no overlap; first option")
        second = sorted(scores, reverse=True)[1] if len(scores) > 1 else 0
        conf = 0.55 + 0.4 * (scores[best] - second) / max(scores[best], 1)
        return Verdict(opts[best], round(min(conf, 0.95), 3), self.name, "word overlap")


# ---------------------------------------------------------------------------
# Model backends
# ---------------------------------------------------------------------------

_SYSTEM = (
    "You make one quick judgment for Incanta, a voice assistant on a Linux desktop. "
    "Reply with a single JSON object and nothing else."
)


def _schema(q: Question) -> dict[str, Any]:
    answer: dict[str, Any] = {"type": "boolean"} if q.kind == YES_NO else {"type": "string", "enum": list(q.options)}
    return {
        "type": "object",
        "properties": {"answer": answer, "confidence": {"type": "number", "minimum": 0, "maximum": 1}},
        "required": ["answer", "confidence"],
    }


def build_prompt(q: Question) -> str:
    """Compact prompt: the question, the material, a little context, the answer shape."""
    ctx = {k: v for k, v in q.context.items() if isinstance(v, (str, int, float, bool)) and v != ""}
    shape = '{"answer": true|false, "confidence": 0..1}' if q.kind == YES_NO else (
        '{"answer": one of ' + json.dumps(list(q.options)) + ', "confidence": 0..1}'
    )
    parts = [f"Question: {q.prompt}", f"Text: {q.text[:600]!r}"]
    if ctx:
        parts.append("Context: " + json.dumps(ctx)[:600])
    parts.append(f"Answer as {shape}")
    return "\n".join(parts)


def parse_answer(raw: str, q: Question, backend: str) -> Verdict | None:
    """Lenient JSON parse; None when the reply does not answer the question."""
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or "answer" not in data:
        return None
    ans = data["answer"]
    if q.kind == YES_NO:
        if isinstance(ans, str):
            ans = {"yes": True, "true": True, "no": False, "false": False}.get(ans.strip().lower())
        if not isinstance(ans, bool):
            return None
    else:
        if ans not in q.options:
            return None
    try:
        conf = float(data.get("confidence", 0.7))
    except (TypeError, ValueError):
        conf = 0.7
    return Verdict(ans, max(0.0, min(conf, 1.0)), backend, str(data.get("reason", ""))[:120])


class OllamaBackend:
    """A small local model through Ollama, constrained by a JSON schema."""

    name = "ollama"

    def __init__(self, url: str = "http://127.0.0.1:11434", model: str = "qwen2.5:0.5b", client: Any = None) -> None:
        self.url = url.rstrip("/") + "/api/chat"
        self.model = model
        self._client = client

    def _http(self) -> Any:
        if self._client is None:
            import httpx

            self._client = httpx.AsyncClient(timeout=5.0)
        return self._client

    async def judge(self, q: Question) -> Verdict | None:
        body = {
            "model": self.model,
            "stream": False,
            "format": _schema(q),
            "options": {"temperature": 0, "num_predict": 40},
            "keep_alive": "30m",
            "messages": [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": build_prompt(q)}],
        }
        resp = await self._http().post(self.url, json=body)
        resp.raise_for_status()
        content = (resp.json().get("message") or {}).get("content", "")
        return parse_answer(content, q, self.name)


class LLMBackend:
    """Any configured provider, asked for a JSON object (OpenAI-compatible ``response_format``)."""

    name = "llm"

    def __init__(self, llm: Any = None, role: str = "fast") -> None:
        self._llm = llm
        self.role = role

    def _client(self) -> Any:
        if self._llm is None:
            from incanta.brain.llm import get_llm

            self._llm = get_llm(self.role)
        return self._llm

    async def judge(self, q: Question) -> Verdict | None:
        msgs = [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": build_prompt(q)}]
        resp = await self._client().chat(msgs, response_format={"type": "json_object"}, temperature=0, max_tokens=60)
        content = resp.choices[0].message.content or ""
        return parse_answer(content, q, self.name)


# ---------------------------------------------------------------------------
# The decider
# ---------------------------------------------------------------------------


class Decider:
    def __init__(
        self,
        backend: Backend | None = None,
        *,
        heuristics: Heuristics | None = None,
        timeout_s: float = 0.4,
        trust_heuristics_above: float = 0.9,
    ) -> None:
        self.backend = backend
        self.heuristics = heuristics or Heuristics()
        self.timeout_s = timeout_s
        self.trust_above = trust_heuristics_above

    async def ask(self, q: Question) -> Verdict:
        t0 = time.perf_counter()
        floor = self.heuristics.judge(q)
        floor.latency_ms = (time.perf_counter() - t0) * 1000
        if self.backend is None or floor.confidence >= self.trust_above:
            return floor
        try:
            v = await asyncio.wait_for(self.backend.judge(q), self.timeout_s)
        except asyncio.TimeoutError:
            log.debug("decider %s timed out on %s", self.backend.name, q.name)
            return replace(floor, reason=f"{floor.reason}; model timed out")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.debug("decider %s failed on %s: %s", self.backend.name, q.name, exc)
            return replace(floor, reason=f"{floor.reason}; model failed")
        if v is None:
            return floor
        v.latency_ms = (time.perf_counter() - t0) * 1000
        if q.name == "wants_stop" and floor.yes:
            return floor  # never talk the user out of stopping
        if v.answer != floor.answer and v.confidence <= floor.confidence:
            return floor
        return v

    # -- named questions ------------------------------------------------------
    async def addressed(self, text: str, *, since_reply_s: float = 99.0, last_reply: str = "",
                        last_command: str = "") -> Verdict:
        """Was ``text`` (heard without a wake word) meant for Incanta?"""
        return await self.ask(Question(
            "addressed",
            "Was this sentence, heard by the microphone right after the assistant spoke, said to the assistant "
            "(a request, question or reply to it) rather than to another person or the room?",
            text, context={"since_reply_s": round(since_reply_s, 1), "last_reply": last_reply[:200],
                           "last_command": last_command[:200]},
        ))

    async def wants_stop(self, text: str) -> Verdict:
        """Is the user asking Incanta to stop what it is doing?"""
        return await self.ask(Question("wants_stop", "Is the user telling the assistant to stop or cancel what it is doing?", text))

    async def step_done(self, step: str, observation: str) -> Verdict:
        """Does ``observation`` show that ``step`` finished?"""
        return await self.ask(Question("step_done", "Does the observation show that this step is finished?",
                                       observation, context={"step": step}))

    async def plan_stale(self, plan: str, change: str) -> Verdict:
        """After ``change`` on screen, does the rest of ``plan`` need rethinking?"""
        return await self.ask(Question("plan_stale", "After this change on screen, does the remaining plan need to be rethought?",
                                       change, context={"plan": plan[:400]}))

    async def pick(self, question: str, options: list[str] | tuple[str, ...], text: str = "",
                   context: dict[str, Any] | None = None) -> Verdict:
        """Pick one of ``options``."""
        return await self.ask(Question("pick", question, text, CHOICE, tuple(options), context or {}))


def build_decider(cfg: Any = None) -> Decider:
    """A decider from ``[decider]`` config. Unknown backends fall back to heuristics."""
    if cfg is None:
        from incanta.config import get_config

        cfg = get_config()
    kind = str(cfg.get("decider.backend", "heuristic") or "heuristic").lower()
    timeout = float(cfg.get("decider.timeout_ms", 400)) / 1000
    trust = float(cfg.get("decider.trust_heuristics_above", 0.9))
    backend: Backend | None = None
    if kind == "ollama":
        backend = OllamaBackend(str(cfg.get("decider.ollama_url", "http://127.0.0.1:11434")),
                                str(cfg.get("decider.ollama_model", "qwen2.5:0.5b")))
    elif kind in ("llm", "structured", "provider"):
        backend = LLMBackend(role=str(cfg.get("decider.llm_role", "fast")))
    elif kind not in ("heuristic", "heuristics", "local", "none", "off"):
        log.warning("unknown decider backend %r; using heuristics", kind)
    return Decider(backend, timeout_s=timeout, trust_heuristics_above=trust)


@lru_cache(maxsize=1)
def get_decider() -> Decider:
    return build_decider()
