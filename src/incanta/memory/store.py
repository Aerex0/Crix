"""File-backed long-term memory.

Layout (``<data_dir>/memory/``)::

    MEMORY.md            durable facts, grouped by "## Category" headings
    notes/YYYY-MM-DD.md  daily notes: session summaries, logged events

Everything is plain Markdown so users can read and edit it. Secrets are
redacted before anything is written.
"""

from __future__ import annotations

import logging
import re
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from incanta.memory.retrieval import BM25, EmbeddingIndex, embeddings_enabled

log = logging.getLogger("incanta.memory")

HEADER = "# Incanta Memory\n\nDurable facts about the user. Edit freely; one fact per bullet.\n"
DAILY_CATEGORIES = {"session", "log", "journal", "daily", "event"}
PRIORITY = ["preference", "profile", "person", "project", "routine", "general"]
_DATE = re.compile(r"\s*<!--\s*(\d{4}-\d{2}-\d{2})\s*-->\s*$")

SECRET_PATTERNS = [
    re.compile(r"\b(?:sk|pk|rk)-(?:[a-z]+-)?[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{5,}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(r"\b(?:bearer)\s+[A-Za-z0-9._\-]{16,}", re.I),
    re.compile(r"\b(api[_ -]?key|token|password|passwd|passphrase|secret|pin)\b(\s*(?:is|=|:)\s*)\S+", re.I),
    re.compile(r"\b(otp|code|verification code)\b(\D{0,12})\d{4,8}\b", re.I),
    re.compile(r"\b(?:\d[ -]?){13,19}\b"),  # card-like numbers
]


def redact(text: str) -> str:
    out = text
    for pat in SECRET_PATTERNS:
        if pat.groups >= 2:
            out = pat.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", out)
        else:
            out = pat.sub("[REDACTED]", out)
    return out


@dataclass
class Entry:
    text: str
    category: str
    source: str  # "MEMORY.md" or "notes/2026-12-20.md"
    date: str = ""

    def render(self) -> str:
        return self.text


class MemoryStore:
    def __init__(self, root: Path | None = None) -> None:
        if root is None:
            from incanta.config import get_config

            root = get_config().data_dir / "memory"
        self.root = Path(root)
        self.notes_dir = self.root / "notes"
        self.file = self.root / "MEMORY.md"
        self.root.mkdir(parents=True, exist_ok=True)
        self.notes_dir.mkdir(exist_ok=True)
        if not self.file.exists():
            self.file.write_text(HEADER, encoding="utf-8")

    # -- parsing ---------------------------------------------------------
    def facts(self) -> list[Entry]:
        out: list[Entry] = []
        category = "general"
        for line in self.file.read_text(encoding="utf-8").splitlines():
            if line.startswith("## "):
                category = line[3:].strip().lower()
                continue
            if line.startswith(("- ", "* ")):
                text = line[2:].strip()
                m = _DATE.search(text)
                date = m.group(1) if m else ""
                text = _DATE.sub("", text).strip()
                if text and not text.startswith("(add "):
                    out.append(Entry(text, category, "MEMORY.md", date))
        return out

    def notes(self, days: int | None = None) -> list[Entry]:
        files = sorted(self.notes_dir.glob("*.md"))
        if days:
            files = files[-days:]
        out: list[Entry] = []
        for f in files:
            date = f.stem
            current: list[str] = []
            for line in f.read_text(encoding="utf-8").splitlines() + ["- "]:
                if line.startswith(("- ", "* ", "#")):
                    if current:
                        text = " ".join(s.strip() for s in current).strip()
                        text = re.sub(r"^\[?\d{1,2}:\d{2}(?::\d{2})?\]?\s*", "", text)
                        text = re.sub(r"category=\S+ source=\S+ confidence=\S+\s*", "", text)
                        if text:
                            out.append(Entry(text, "note", f"notes/{f.name}", date))
                    current = [line[2:]] if line.startswith(("- ", "* ")) else []
                elif current and line.strip():
                    current.append(line)
        return out

    def all_entries(self) -> list[Entry]:
        return self.facts() + self.notes()

    # -- writing ---------------------------------------------------------
    def remember(self, note: str, category: str = "general") -> str:
        text = redact(" ".join(note.split()))
        if not text:
            return "Nothing to remember."
        category = (category or "general").strip().lower()
        if category in DAILY_CATEGORIES:
            self.log(text, category)
            return "Noted in today's log."
        from rapidfuzz import fuzz

        for e in self.facts():
            if fuzz.token_sort_ratio(e.text.lower(), text.lower()) >= 92:
                return f"I already know that: {e.text}"
        today = datetime.now().strftime("%Y-%m-%d")
        lines = self.file.read_text(encoding="utf-8").rstrip("\n").splitlines()
        heading = f"## {category.title()}"
        bullet = f"- {text} <!-- {today} -->"
        try:
            idx = next(i for i, ln in enumerate(lines) if ln.strip().lower() == heading.lower())
            end = idx + 1
            while end < len(lines) and not lines[end].startswith("## "):
                end += 1
            while end > idx + 1 and not lines[end - 1].strip():
                end -= 1
            lines.insert(end, bullet)
        except StopIteration:
            lines += ["", heading, bullet]
        self.file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return f"Remembered: {text}"

    def log(self, text: str, category: str = "log") -> Path:
        now = datetime.now()
        f = self.notes_dir / f"{now:%Y-%m-%d}.md"
        if not f.exists():
            f.write_text(f"# {now:%Y-%m-%d}\n\n", encoding="utf-8")
        with f.open("a", encoding="utf-8") as fh:
            fh.write(f"- {now:%H:%M} [{category}] {redact(text)}\n")
        return f

    # -- retrieval -------------------------------------------------------
    async def search(self, query: str, k: int = 5) -> list[tuple[Entry, float]]:
        entries = self.all_entries()
        if not entries:
            return []
        docs = [f"{e.category} {e.text}" for e in entries]
        bm = BM25(docs).scores(query)
        top = max(bm) or 1.0
        scores = [s / top for s in bm]
        if embeddings_enabled():
            try:
                emb = await EmbeddingIndex(self.root / ".embeddings.json").scores(query, docs)
                scores = [0.5 * b + 0.5 * max(0.0, (e - 0.2) / 0.8) for b, e in zip(scores, emb)]
            except Exception as ex:  # noqa: BLE001
                log.info("embedding search unavailable (%s); BM25 only", ex)
        ranked = sorted(zip(entries, scores), key=lambda x: -x[1])
        return [(e, s) for e, s in ranked[:k] if s > 0.05]

    def search_sync(self, query: str, k: int = 5) -> list[tuple[Entry, float]]:
        entries = self.all_entries()
        if not entries:
            return []
        idx = BM25([f"{e.category} {e.text}" for e in entries])
        return [(entries[i], s) for i, s in idx.top(query, k)]

    def forget(self, query: str, limit: int = 3) -> list[Entry]:
        """Delete the best-matching facts (and note lines). Returns what was removed."""
        q = query.strip().lower()
        facts = self.facts()
        hits = [e for e in facts if q and q in e.text.lower()]
        if not hits:
            ranked = self.search_sync(query, k=limit)
            if ranked:
                best = ranked[0][1]
                hits = [e for e, s in ranked if s >= 0.6 * best and s > 0.5]
        hits = hits[:limit]
        if not hits:
            return []
        by_source: dict[str, list[Entry]] = {}
        for e in hits:
            by_source.setdefault(e.source, []).append(e)
        for source, items in by_source.items():
            path = self.root / source
            texts = [e.text for e in items]
            kept = []
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.startswith(("- ", "* ")) and any(t and t in line for t in texts):
                    continue
                kept.append(line)
            path.write_text("\n".join(kept) + "\n", encoding="utf-8")
        return hits

    # -- prompt context --------------------------------------------------
    def context_snippet(self, max_chars: int = 1200, query: str | None = None) -> str:
        """Compact, capped block of the most useful facts for the system prompt."""
        facts = self.facts()
        if not facts and not query:
            return ""
        rank = {c: i for i, c in enumerate(PRIORITY)}
        # categories by priority, newest first within a category
        grouped: dict[str, list[Entry]] = {}
        for e in facts:
            grouped.setdefault(e.category, []).append(e)
        lines: list[str] = []
        if query:
            rel = [e for e, _ in self.search_sync(query, k=4) if e.source != "MEMORY.md"]
            lines += [f"- (from {e.date}) {e.text}" for e in rel]
        for cat in sorted(grouped, key=lambda c: rank.get(c, len(PRIORITY))):
            items = sorted(grouped[cat], key=lambda e: e.date, reverse=True)
            lines += [f"- [{cat}] {e.text}" for e in items]
        out, used = [], 0
        for ln in lines:
            if used + len(ln) + 1 > max_chars:
                break
            out.append(ln)
            used += len(ln) + 1
        return "What you know about the user:\n" + "\n".join(out) if out else ""

    # -- migration -------------------------------------------------------
    def migrate_legacy(self, project_root: Path | None = None) -> str:
        """Import the 0.1 prototype's ./MEMORY.md and ./memory/*.md once."""
        root = Path(project_root or Path.cwd())
        marker = self.root / ".migrated"
        if marker.exists():
            return "Already migrated."
        if not (root / "MEMORY.md").is_file() or (root / "MEMORY.md").resolve() == self.file.resolve():
            return "No legacy memory found."  # only a 0.1 checkout has ./MEMORY.md
        imported = 0
        old = root / "MEMORY.md"
        if old.is_file() and old.resolve() != self.file.resolve():
            category = "general"
            for line in old.read_text(encoding="utf-8").splitlines():
                if line.startswith("## "):
                    category = line[3:].strip().lower()
                elif line.startswith(("- ", "* ")):
                    text = line[2:].strip()
                    if text and not text.startswith("(add "):
                        if not self.remember(text, category).startswith("I already"):
                            imported += 1
        old_dir = root / "memory"
        if old_dir.is_dir():
            for f in sorted(old_dir.glob("*.md")):
                dest = self.notes_dir / f.name
                if not dest.exists():
                    shutil.copy2(f, dest)
                    imported += 1
        marker.write_text(f"{datetime.now().isoformat()} from {root}\n", encoding="utf-8")
        return f"Imported {imported} memory items from {root}."
