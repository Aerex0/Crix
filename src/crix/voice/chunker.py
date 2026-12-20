"""Sentence chunking and speech text cleanup for streaming TTS.

The LLM streams text in arbitrary pieces; TTS wants whole sentences. The first
chunk is allowed to break at a clause (comma, colon) once it is long enough, so
the first audio starts sooner.
"""

from __future__ import annotations

import re
from typing import AsyncIterator, Iterable

_SENT_END = re.compile(r"([.!?…]+[\"')\]]*)(\s+|$)|\n+")
_CLAUSE_END = re.compile(r"([,;:—–])\s+")
_ABBREV = re.compile(r"(?:\b(?:mr|mrs|ms|dr|st|vs|etc|e\.g|i\.e|no|approx)|\b[A-Z]|\d)\.$", re.I)

_MD_CODEBLOCK = re.compile(r"```.*?```", re.S)
_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_URL = re.compile(r"https?://\S+")
_MD_MARKS = re.compile(r"(\*\*|__|\*|`|^#{1,6}\s*|^\s*[-*+]\s+|^\s*>\s*)", re.M)


def clean_for_speech(text: str) -> str:
    """Strip markdown, code blocks and raw URLs so TTS doesn't read symbols aloud."""
    text = _MD_CODEBLOCK.sub(" ", text)
    text = _MD_LINK.sub(r"\1", text)
    text = _URL.sub("a link", text)
    text = _MD_MARKS.sub("", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


class SentenceChunker:
    def __init__(self, first_min_chars: int = 28, max_chars: int = 220) -> None:
        self.first_min_chars = first_min_chars
        self.max_chars = max_chars
        self._buf = ""
        self._emitted = 0

    def push(self, delta: str) -> list[str]:
        # Code is never read aloud: drop closed ``` blocks, hold text after an open fence.
        self._buf = _MD_CODEBLOCK.sub(" ", self._buf + delta)
        out: list[str] = []
        while True:
            piece = self._next_piece()
            if piece is None:
                break
            out.extend(self._emit(piece))
        return out

    def flush(self) -> list[str]:
        piece, self._buf = self._buf.split("```", 1)[0], ""
        return self._emit(piece)

    def _emit(self, piece: str) -> list[str]:
        text = clean_for_speech(piece)
        if not text or not re.search(r"\w", text):
            return []
        self._emitted += 1
        return [text]

    def _next_piece(self) -> str | None:
        fence = self._buf.find("```")
        if fence == 0:
            return None
        buf = self._buf if fence < 0 else self._buf[:fence]
        rest = "" if fence < 0 else self._buf[fence:]
        piece = self._split(buf)
        if piece is not None:
            self._buf += rest
        return piece

    def _split(self, buf: str) -> str | None:
        for m in _SENT_END.finditer(buf):
            end = m.end()
            head = buf[: m.start(1) if m.group(1) else m.start()] + (m.group(1) or "")
            if m.group(1) and m.group(2) == "":
                return None  # sentence end at buffer edge: wait, it may be "3.14" or "e.g."
            if m.group(1) and _ABBREV.search(head.rstrip()):
                continue
            self._buf = buf[end:]
            return buf[:end]
        if self._emitted == 0 and len(buf) >= self.first_min_chars:
            m = _CLAUSE_END.search(buf, self.first_min_chars // 2)
            if m:
                self._buf = buf[m.end():]
                return buf[: m.end()]
        if len(buf) >= self.max_chars:
            cut = buf.rfind(" ", 0, self.max_chars)
            cut = cut if cut > 0 else self.max_chars
            self._buf = buf[cut:]
            return buf[:cut]
        return None


def chunk_text(parts: Iterable[str], **kw: int) -> list[str]:
    c = SentenceChunker(**kw)
    out: list[str] = []
    for p in parts:
        out.extend(c.push(p))
    return out + c.flush()


async def chunk_stream(parts: AsyncIterator[str], **kw: int) -> AsyncIterator[str]:
    c = SentenceChunker(**kw)
    async for p in parts:
        for s in c.push(p):
            yield s
    for s in c.flush():
        yield s
