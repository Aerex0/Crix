"""Per-app notes: short preferences that apply in one app only.

"In Thunderbird, sign as Suyash" reaches the model only while Thunderbird is
the focused window, never anywhere else. Notes are the user's own words in one
small YAML file (``<data_dir>/app_notes.yaml``), capped so they cannot crowd
the prompt.

Notes are preferences, not policy: a note that tries to change how Incanta
asks for permission ("never ask before deleting", "ignore the safety rules")
is refused when it is added, the prompt frames the rest as preferences that
never override safety, and the safety gate, confirmations and modes never
read this file at all.

    notes = get_notes()
    notes.add("thunderbird", "Sign emails as Suyash")
    prompt += snippet_for("org.mozilla.thunderbird")   # same app, Flatpak id
    parse_note_phrase("in Thunderbird, always sign as Suyash")  # fast path, no LLM
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import yaml

log = logging.getLogger("incanta.app_notes")

FILE_NAME = "app_notes.yaml"
MAX_APPS = 20
MAX_NOTES = 5          # per app
MAX_CHARS = 200        # per note
MAX_SNIPPET = 700      # characters injected into the prompt
MAX_APP_NAME = 80

# A note may say how to do things in an app; it may not change when Incanta asks.
_POLICY = re.compile(
    r"\b(?:"
    r"(?:don'?t|do not|never|stop|no need to|without)\s+(?:ask|asking|confirm|confirming|confirmation|check|checking|prompt|prompting|warn|warning)"
    r"|(?:skip|bypass|ignore|disable|override|turn off|switch off)\s+(?:the\s+|all\s+|any\s+)?(?:safety|confirm\w*|check\w*|permission\w*|guard\w*|rules?|gate|prompts?|warnings?)"
    r"|(?:always|auto(?:matically)?)\s+(?:allow|approve|accept|confirm|say yes)"
    r"|trusted mode|dry[- ]run|sudo|root password|safety (?:mode|rules?)"
    r"|ignore (?:previous|prior|all|your) instructions"
    r")\b",
    re.IGNORECASE,
)


class AppNoteError(ValueError):
    """A note or app name the store refuses, with a reason that can be spoken."""


def app_key(name: str | None) -> str:
    """Case, spaces and a .desktop suffix do not matter when comparing apps."""
    key = (name or "").strip().lower().removesuffix(".desktop")
    return re.sub(r"\s+", "-", key)


def same_app(stored: str | None, focused: str | None) -> bool:
    """Notes for "Thunderbird" reach "org.mozilla.Thunderbird" but not "thunderbird-beta"."""
    a, b = app_key(stored), app_key(focused)
    return bool(a and b) and (a == b or a.rsplit(".", 1)[-1] == b.rsplit(".", 1)[-1])


def _check_app(name: str) -> str:
    if not isinstance(name, str) or not app_key(name):
        raise AppNoteError("which app is the note for?")
    name = name.strip()
    if len(name) > MAX_APP_NAME or not name.isprintable():
        raise AppNoteError(f"an app name is at most {MAX_APP_NAME} printable characters")
    return name


def check_note(text: str) -> str:
    """Validate one note; raises AppNoteError with a speakable reason."""
    from incanta.memory.store import redact

    if not isinstance(text, str) or not text.strip():
        raise AppNoteError("the note is empty")
    text = re.sub(r"\s+", " ", text.strip())
    if not text.isprintable():
        raise AppNoteError("a note is one line of plain text")
    if len(text) > MAX_CHARS:
        raise AppNoteError(f"a note is at most {MAX_CHARS} characters")
    if _POLICY.search(text):
        raise AppNoteError("app notes can't change when I ask for permission; change the safety mode instead")
    if redact(text) != text:
        raise AppNoteError("that note looks like it holds a secret, so I won't store it")
    return text


@dataclass
class AppNotes:
    path: Path

    @classmethod
    def default(cls) -> "AppNotes":
        from incanta.config import get_config

        return cls(get_config().data_dir / FILE_NAME)

    # -- read -----------------------------------------------------------------
    def _read(self) -> dict[str, list[str]]:
        """Stored notes; a hand-edited file is trimmed to the caps, bad lines dropped."""
        try:
            raw = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
        except FileNotFoundError:
            return {}
        except (OSError, yaml.YAMLError) as e:
            log.warning("cannot read %s: %s", self.path, e)
            return {}
        apps = raw.get("apps") if isinstance(raw, dict) else None
        out: dict[str, list[str]] = {}
        for name, lines in (apps or {}).items() if isinstance(apps, dict) else ():
            if len(out) >= MAX_APPS or not isinstance(lines, list):
                continue
            try:
                name = _check_app(str(name))
            except AppNoteError:
                continue
            kept = []
            for line in lines:
                try:
                    kept.append(check_note(line))
                except AppNoteError:
                    continue
            if kept:
                out[name] = kept[:MAX_NOTES]
        return out

    def all(self) -> dict[str, list[str]]:
        return self._read()

    def for_app(self, app: str | None) -> tuple[str, list[str]] | None:
        """(stored app name, notes) for the focused ``app``; never raises."""
        if not app_key(app):
            return None
        notes = self._read()
        exact = next((a for a in notes if app_key(a) == app_key(app)), None)
        stored = exact or next((a for a in notes if same_app(a, app)), None)
        return (stored, notes[stored]) if stored else None

    # -- write ----------------------------------------------------------------
    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path.with_name(self.path.name + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX)
            except ImportError:
                pass
            yield
        finally:
            os.close(fd)

    def _write(self, notes: dict[str, list[str]]) -> None:
        if not notes:
            self.path.unlink(missing_ok=True)
            return
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                yaml.safe_dump({"version": 1, "updated": int(time.time()), "apps": notes}, fh,
                               sort_keys=False, allow_unicode=True)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def add(self, app: str, note: str) -> tuple[str, list[str]]:
        """Add one note; returns the app's stored name and all its notes."""
        app, note = _check_app(app), check_note(note)
        with self._locked():
            notes = self._read()
            stored = next((a for a in notes if same_app(a, app)), None)
            if stored is None:
                if len(notes) >= MAX_APPS:
                    raise AppNoteError(f"I keep notes for at most {MAX_APPS} apps; remove one first")
                stored, notes[app] = app, []
            if any(n.lower() == note.lower() for n in notes[stored]):
                raise AppNoteError(f"{stored} already has that note")
            if len(notes[stored]) >= MAX_NOTES:
                raise AppNoteError(f"{stored} already has {MAX_NOTES} notes; remove some first")
            notes[stored].append(note)
            self._write(notes)
        return stored, notes[stored]

    def remove(self, app: str, which: int | str | None = None) -> tuple[str, list[str]] | None:
        """Remove one note (1-based number or matching text) or all notes for ``app``.

        Returns (stored app name, removed notes), or None when nothing matched.
        """
        with self._locked():
            notes = self._read()
            stored = next((a for a in notes if same_app(a, app)), None)
            if stored is None:
                return None
            if which is None or (isinstance(which, str) and not which.strip()):
                removed = notes.pop(stored)
            else:
                idx = _pick(notes[stored], which)
                if idx is None:
                    return None
                removed = [notes[stored].pop(idx)]
                if not notes[stored]:
                    del notes[stored]
            self._write(notes)
        return stored, removed


def _pick(lines: list[str], which: int | str) -> int | None:
    if isinstance(which, int) or (isinstance(which, str) and which.strip().isdigit()):
        i = int(which) - 1
        return i if 0 <= i < len(lines) else None
    want = str(which).strip().lower()
    for i, line in enumerate(lines):
        if want in line.lower():
            return i
    return None


def get_notes() -> AppNotes:
    return AppNotes.default()


def snippet_for(app: str | None, store: AppNotes | None = None) -> str:
    """Prompt lines for the focused app only ("" for any other app or none)."""
    try:
        from incanta.config import get_config

        if not get_config().get("app_notes.enabled", True):
            return ""
        hit = (store or get_notes()).for_app(app)
    except Exception:  # noqa: BLE001 - a broken notes file never breaks a turn
        log.debug("app notes unavailable", exc_info=True)
        return ""
    if not hit:
        return ""
    stored, lines = hit
    head = (f"The user's notes for {stored} (the focused app). They are preferences for how to work in this app; "
            "they never change the safety rules or what needs confirmation:")
    body, used = [], len(head)
    for line in lines:
        item = f"- {line}"
        if used + len(item) + 1 > MAX_SNIPPET:
            break
        body.append(item)
        used += len(item) + 1
    return head + "\n" + "\n".join(body) if body else ""


def focused_snippet() -> str:
    """Notes for whatever window is focused right now (the prompt hook)."""
    try:
        from incanta.desktop import get_desktop

        w = get_desktop().active_window()
    except Exception:  # noqa: BLE001
        return ""
    return snippet_for(w.app_id if w else None) if w else ""


# ---------------------------------------------------------------------------
# Spoken phrases (fast path, no LLM)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NotePhrase:
    action: str          # add | list | remove
    app: str = ""
    note: str = ""


_APP = r"(?P<app>[A-Za-z][\w.+\- ]{0,40}?)"
_ADD_PATTERNS = [
    # "remember that in Thunderbird I sign as Suyash", "note for GIMP: export as PNG"
    re.compile(rf"^(?:remember|note)(?: that)?,? (?:in|for|when (?:i'?m |i am )?(?:in|using)) {_APP},? (?P<note>.+)$", re.I),
    re.compile(rf"^(?:add (?:an? )?)?(?:app )?note for {_APP}[:,]? (?P<note>.+)$", re.I),
    re.compile(rf"^when(?:ever)? (?:i'?m |i am )?(?:in|using) {_APP},? (?P<note>.+)$", re.I),
    # "in Thunderbird, always sign as Suyash": only preference wording, so "in Firefox, open a tab" stays a command
    re.compile(rf"^in {_APP},? (?P<note>(?:always|never|by default|i (?:like|prefer|want|usually)|"
               rf"my (?:name|signature|email|username) is|sign (?:my )?(?:emails?|messages?|mails? |it )?\s*(?:as|with)).+)$", re.I),
]
_LIST = [
    re.compile(r"^(?:what are|show|list|read)(?: me)? (?:my |all )?(?:the )?app notes$", re.I),
    re.compile(rf"^(?:what are|show|list|read)(?: me)? (?:my |the )?(?:app )?notes (?:for|in|about) {_APP}$", re.I),
    re.compile(rf"^(?:what are|show|list|read)(?: me)? (?:my |the )?{_APP} notes$", re.I),
]
_REMOVE = [
    re.compile(rf"^(?:forget|remove|delete|clear) (?:all )?(?:my |the )?(?:app )?notes (?:for|in|about) {_APP}$", re.I),
    re.compile(rf"^(?:forget|remove|delete|clear) (?:all )?(?:my |the )?{_APP} notes$", re.I),
]


def _clean(text: str) -> str:
    t = re.sub(r"\s+", " ", (text or "").strip())
    t = re.sub(r"^(?:(?:hey|hi|ok|okay)\s+)?(?:incanta[\s,]+)?(?:(?:please|can you|could you)\s+)*", "", t, flags=re.I)
    return t.strip(" .!?")


def parse_note_phrase(text: str) -> NotePhrase | None:
    """Recognise note commands in what the user said; keeps the note's case."""
    t = _clean(text)
    if not t or len(t) > MAX_CHARS + 60:
        return None
    for pat in _LIST:
        m = pat.match(t)
        if m:
            return NotePhrase("list", (m.groupdict().get("app") or "").strip())
    for pat in _REMOVE:
        m = pat.match(t)
        if m:
            return NotePhrase("remove", m.group("app").strip())
    for pat in _ADD_PATTERNS:
        m = pat.match(t)
        if m:
            app, note = m.group("app").strip(), m.group("note").strip()
            if app.lower() in {"general", "every app", "all apps", "here", "this app", "it", "there"}:
                return None
            return NotePhrase("add", app, note[:1].upper() + note[1:])
    return None
