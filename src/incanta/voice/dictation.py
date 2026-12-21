"""Dictation: everything said is typed into the focused window.

Spoken edit commands:
  "new line" / "new paragraph"            → Enter / Enter Enter
  "period", "comma", "question mark", ... → punctuation, attached to the last word
  "delete that" / "scratch that"          → erase the last dictated phrase
  "stop dictation"                        → leave dictation mode

``parse_dictation(text)`` is pure (unit-tested); ``DictationSession`` applies
the ops through ``incanta.input.get_input()``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Literal

log = logging.getLogger("incanta.voice.dictation")

START_RE = re.compile(r"^\W*(?:(?:hey\s+)?incanta\W*)?(?:start|begin|enable|turn on)\s+(?:the\s+)?dictation(?:\s+mode)?\W*$", re.I)
STOP_RE = re.compile(r"\b(?:stop|end|exit|finish|turn off|disable)\s+dictation\b", re.I)
UNDO_RE = re.compile(r"^\W*(?:delete that|scratch that|undo that|remove that)\W*$", re.I)

_PUNCT = [
    (r"question mark", "?"), (r"exclamation (?:mark|point)", "!"), (r"full stop", "."), (r"period", "."),
    (r"comma", ","), (r"semicolon", ";"), (r"colon", ":"), (r"ellipsis", "…"),
    (r"open (?:paren|parenthesis)", "("), (r"close (?:paren|parenthesis)", ")"),
    (r"(?:open|close) quote", '"'),
]
_TOKEN_RE = re.compile(
    r"\b(new paragraph|new line|newline|" + "|".join(p for p, _ in _PUNCT) + r")\b[.,!?]?",
    re.I,
)
_PUNCT_MAP = [(re.compile(rf"^{p}$", re.I), s) for p, s in _PUNCT]


@dataclass
class Op:
    kind: Literal["type", "key", "undo", "stop"]
    value: str = ""


def _punct_for(word: str) -> str | None:
    for rx, sym in _PUNCT_MAP:
        if rx.match(word):
            return sym
    return None


def parse_dictation(text: str) -> list[Op]:
    """Turn one dictated utterance into typing ops."""
    text = text.strip()
    if not text:
        return []
    if UNDO_RE.match(text):
        return [Op("undo")]
    stop = STOP_RE.search(text)
    if stop:
        before = text[: stop.start()].strip(" ,.")
        return (parse_dictation(before) if before else []) + [Op("stop")]

    ops: list[Op] = []
    buf = ""
    pos = 0
    for m in _TOKEN_RE.finditer(text):
        buf += text[pos:m.start()]
        pos = m.end()
        word = m.group(1).lower()
        if word in ("new line", "newline", "new paragraph"):
            if buf.strip():
                ops.append(Op("type", buf.strip()))
            buf = ""
            ops.append(Op("key", "Return"))
            if word == "new paragraph":
                ops.append(Op("key", "Return"))
            continue
        sym = _punct_for(word) or ""
        # Whisper often adds its own punctuation before the spoken one ("hello, comma").
        buf = re.sub(r"[\s.,;:!?]+$", "", buf) + sym
    buf += text[pos:]
    buf = re.sub(r"\s+([.,;:!?])", r"\1", buf).strip()
    if buf:
        ops.append(Op("type", buf))
    return ops


class DictationSession:
    """Applies dictation ops, remembering what was typed so "scratch that" works."""

    def __init__(self, backend: Any = None) -> None:
        self._backend = backend
        self.history: list[str] = []   # typed strings (incl. "\n") in order, for undo
        self.at_line_start = True

    @property
    def backend(self) -> Any:
        if self._backend is None:
            from incanta.input import get_input

            self._backend = get_input()
        return self._backend

    def apply(self, text: str) -> bool:
        """Type ``text`` (sync; call via to_thread). Returns False when dictation should stop."""
        keep_going = True
        for op in parse_dictation(text):
            if op.kind == "stop":
                keep_going = False
            elif op.kind == "undo":
                self._undo()
            elif op.kind == "key":
                self.backend.key(op.value)
                self.history.append("\n")
                self.at_line_start = True
            elif op.kind == "type":
                chunk = op.value if self.at_line_start else " " + op.value
                if chunk.strip() and chunk.strip()[0] in ".,;:!?" and not self.at_line_start:
                    chunk = chunk.lstrip()
                self.backend.type_text(chunk)
                self.history.append(chunk)
                self.at_line_start = False
        return keep_going

    def _undo(self) -> None:
        if not self.history:
            return
        last = self.history.pop()
        for _ in range(len(last)):
            self.backend.key("BackSpace")
        self.at_line_start = not self.history or self.history[-1] == "\n"
