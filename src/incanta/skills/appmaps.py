"""App maps: Incanta remembers how it did a task in an app and replays it with no model call.

A map entry is a *path*, not a recording of pixels:

    app:     the window class ("org.mozilla.thunderbird")
    intent:  the request with its variable parts as slots ("email {name} about {subject}")
    steps:   element locators (role + name + ancestor chain + optional index),
             keys and typed text with slot placeholders

Maps live as readable YAML in ``<data_dir>/appmaps/<app>.yaml`` so they can be
read, fixed by hand and shared like skills. The flow:

    plan = match_plan("search for cats", app="firefox")     # no LLM, ~1 ms
    out = await replay(ctx, plan)                           # element-checked steps
    if not out.ok:
        ... planner continues from out.handoff() ...
        record_success(task, app, out.executed + planner_steps, heal=plan)

``record_success`` is also what the agent calls after any successful screen task,
so every task the planner solves once becomes a zero-model replay next time.

Every replayed step re-reads the screen through ``incanta.perception.elements``
(snapshot, locate, act with a stale-target re-check), waits for the screen to
settle instead of sleeping, and passes ``incanta.safety.gate.check`` when that
module is available. Any mismatch stops the replay and hands back to the
planner with what was done so far; a replay never guesses.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Iterator, Sequence

import yaml

log = logging.getLogger("incanta.appmaps")

VERSION = 1
MAX_STEPS = 40
MAX_ENTRIES = 200            # per app; least useful entries are evicted first
MAX_SLOT_TOKENS = 12         # one slot never swallows more words than this
MAX_UTTERANCE_TOKENS = 40
MAX_TEXT = 500               # typed text kept in a map
DISABLE_AFTER_FAILS = 3      # consecutive failures before an entry stops matching
ANCESTOR_DEPTH = 3

ACTIONS = ("press", "focus", "type", "set", "keys", "click_at")
SLOT_RE = re.compile(r"\{([a-z][a-z0-9_]*)\}")

# Container roles worth naming in an ancestor chain (geometry fallback only).
CONTAINER_ROLES = {
    "dialog", "frame", "window", "panel", "filler", "tool bar", "toolbar", "menu bar", "menu", "list",
    "list box", "tree", "tree table", "table", "page tab list", "page tab", "tab", "tab list", "group",
    "form", "section", "scroll pane", "split pane", "document web", "document frame", "landmark",
    "navigation", "status bar", "header", "footer", "grouping", "popup menu", "alert",
}

ROLE_SYNONYMS = {
    "push button": "button", "toggle button": "button", "button": "button",
    "text": "entry", "entry": "entry", "textbox": "entry", "text field": "entry", "search box": "entry",
    "editbar": "entry", "page tab": "tab", "tab": "tab", "menu item": "menuitem", "menuitem": "menuitem",
    "check box": "checkbox", "checkbox": "checkbox", "radio button": "radio", "radio": "radio",
    "combo box": "combobox", "combobox": "combobox", "list item": "listitem", "listitem": "listitem",
    "link": "link", "toolbar": "tool bar", "tool bar": "tool bar",
}

# Words a user may add or drop without changing the request.
FILLER = {
    "a", "an", "the", "please", "now", "for", "me", "my", "to", "and", "then", "just", "can", "you",
    "could", "would", "in", "on", "this", "that", "it", "up", "some", "quickly", "real", "quick",
}

# Words in front of a typed value that say what kind of slot it is.
_SLOT_HINTS: tuple[tuple[frozenset[str], str], ...] = (
    (frozenset({"search", "for", "find", "lookup", "look", "up", "google", "query", "searching"}), "query"),
    (frozenset({"to", "email", "mail", "message", "text", "call", "dm", "ping", "with", "contact"}), "name"),
    (frozenset({"named", "called", "titled", "name"}), "name"),
    (frozenset({"subject", "about", "re"}), "subject"),
    (frozenset({"say", "saying", "write", "type", "reply", "that"}), "text"),
    (frozenset({"go", "goto", "open", "url", "visit", "site"}), "target"),
)

_PREFIX = re.compile(
    r"^(?:(?:hey|hi|ok|okay|yo)\s+)?(?:incanta[\s,]+)?(?:(?:please|can you|could you|would you|will you|kindly)\s+)*",
    re.IGNORECASE,
)
_SUFFIX = re.compile(r"(?:\s+(?:please|for me|now|right now|thanks|thank you))+$", re.IGNORECASE)


class AppMapError(ValueError):
    """A map file or entry this build refuses, with the reason."""


# ---------------------------------------------------------------------------
# Config and storage
# ---------------------------------------------------------------------------


def _cfg(key: str, default: Any) -> Any:
    try:
        from incanta.config import get_config

        value = get_config().get(f"appmaps.{key}", default)
        return default if value in ("", None) else value
    except Exception:  # noqa: BLE001 - config must never break a replay
        return default


def enabled() -> bool:
    return bool(_cfg("enabled", True))


def maps_dir() -> Path:
    custom = _cfg("dir", "")
    if custom:
        p = Path(str(custom)).expanduser()
    else:
        from incanta.config import get_config

        p = get_config().data_dir / "appmaps"
    p.mkdir(parents=True, exist_ok=True)
    return p


def app_key(name: str | None) -> str:
    """How app names compare: case, spaces and a .desktop suffix do not matter."""
    key = (name or "").strip().lower()
    key = key.removesuffix(".desktop")
    return re.sub(r"\s+", "-", key)


def same_app(a: str | None, b: str | None) -> bool:
    """True when two window classes name the same app.

    "org.mozilla.thunderbird" and "thunderbird" match (reverse-DNS ids differ
    between Flatpak and distro builds), but "thunderbird-beta" does not.
    """
    ka, kb = app_key(a), app_key(b)
    if not ka or not kb:
        return False
    return ka == kb or ka.rsplit(".", 1)[-1] == kb.rsplit(".", 1)[-1]


def _file_slug(app: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "-", app_key(app)).strip("-.") or "app"


def map_path(app: str) -> Path:
    return maps_dir() / f"{_file_slug(app)}.yaml"


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Locator:
    """Finds one element again: role + name, narrowed by ancestors and an index."""

    role: str
    name: str = ""
    within: tuple[str, ...] = ()    # ancestor chain as "role:name", nearest first
    index: int | None = None        # nth of several identical role+name elements

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"role": self.role, "name": self.name}
        if self.within:
            d["within"] = list(self.within)
        if self.index is not None:
            d["index"] = self.index
        return d

    @classmethod
    def from_dict(cls, d: Any) -> "Locator":
        if not isinstance(d, dict) or not isinstance(d.get("role"), str) or not d["role"].strip():
            raise AppMapError("a locator needs a role")
        name = d.get("name", "")
        within = d.get("within") or []
        index = d.get("index")
        if not isinstance(name, str) or not isinstance(within, list) or not all(isinstance(w, str) for w in within):
            raise AppMapError("locator name must be text and within a list of 'role:name' strings")
        if index is not None and (type(index) is not int or index < 0):
            raise AppMapError("locator index must be a whole number")
        return cls(d["role"].strip(), name, tuple(within[:ANCESTOR_DEPTH]), index)

    def describe(self) -> str:
        where = f" in {self.within[0]}" if self.within else ""
        nth = f" #{self.index + 1}" if self.index is not None else ""
        return f'{self.role} "{self.name}"{nth}{where}'


@dataclass
class MapStep:
    action: str                                 # one of ACTIONS
    target: Locator | None = None
    text: str | None = None                     # type/set; may hold {slots}
    keys: str | None = None                     # keys, e.g. "ctrl+l" or "Return"
    at: tuple[float, float] | None = None       # click_at: fraction of the window size
    low_confidence: bool = False

    def to_dict(self) -> dict[str, Any]:
        if self.action in ("press", "focus"):
            return {self.action: self.target.to_dict() if self.target else {}}
        if self.action in ("type", "set"):
            d: dict[str, Any] = {self.action: self.text or ""}
            if self.target:
                d["into"] = self.target.to_dict()
            return d
        if self.action == "keys":
            return {"keys": self.keys or ""}
        d = {"click_at": [round(self.at[0], 4), round(self.at[1], 4)] if self.at else [0, 0]}
        d["low_confidence"] = True
        return d

    @classmethod
    def from_dict(cls, d: Any) -> "MapStep":
        if not isinstance(d, dict):
            raise AppMapError(f"a step is a mapping, not {type(d).__name__}")
        action = next((a for a in ACTIONS if a in d), None)
        if action is None:
            raise AppMapError(f"a step needs one of: {', '.join(ACTIONS)}")
        if action in ("press", "focus"):
            return cls(action, target=Locator.from_dict(d[action]))
        if action in ("type", "set"):
            text = d[action]
            if not isinstance(text, str) or len(text) > MAX_TEXT:
                raise AppMapError(f"{action} text must be at most {MAX_TEXT} characters")
            into = Locator.from_dict(d["into"]) if d.get("into") else None
            return cls(action, target=into, text=text)
        if action == "keys":
            keys = d["keys"]
            if not isinstance(keys, str) or not keys.strip() or len(keys) > 64:
                raise AppMapError("keys must be a short key combo like ctrl+l")
            return cls("keys", keys=keys.strip())
        at = d["click_at"]
        if (not isinstance(at, (list, tuple)) or len(at) != 2
                or not all(isinstance(v, (int, float)) and 0 <= v <= 1 for v in at)):
            raise AppMapError("click_at is [x, y] as fractions of the window")
        return cls("click_at", at=(float(at[0]), float(at[1])), low_confidence=True)

    def describe(self, slots: dict[str, str] | None = None) -> str:
        if self.action in ("press", "focus"):
            return f"{self.action} {self.target.describe() if self.target else '?'}"
        if self.action in ("type", "set"):
            into = f" into {self.target.describe()}" if self.target else ""
            return f"{self.action} {fill(self.text or '', slots)!r}{into}"
        if self.action == "keys":
            return f"keys {self.keys}"
        return f"click at {self.at} of the window (low confidence)"


def _new_stats() -> dict[str, Any]:
    return {"uses": 0, "ok": 0, "fails": 0, "streak_fails": 0, "healed": 0,
            "created": int(time.time()), "last_used": 0}


@dataclass
class MapEntry:
    intent: str
    steps: list[MapStep]
    id: str = ""
    aliases: list[str] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=_new_stats)

    def __post_init__(self) -> None:
        if not self.id:
            self.id = _slug(self.intent)

    @property
    def templates(self) -> list[str]:
        return [self.intent, *self.aliases]

    @property
    def slots(self) -> list[str]:
        seen: list[str] = []
        for name in SLOT_RE.findall(self.intent):
            if name not in seen:
                seen.append(name)
        return seen

    @property
    def low_confidence(self) -> bool:
        return any(s.low_confidence for s in self.steps)

    @property
    def disabled(self) -> bool:
        return int(self.stats.get("streak_fails", 0)) >= DISABLE_AFTER_FAILS

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"id": self.id, "intent": self.intent}
        if self.aliases:
            d["aliases"] = list(self.aliases)
        d["steps"] = [s.to_dict() for s in self.steps]
        d["stats"] = dict(self.stats)
        return d

    @classmethod
    def from_dict(cls, d: Any) -> "MapEntry":
        if not isinstance(d, dict) or not isinstance(d.get("intent"), str) or not d["intent"].strip():
            raise AppMapError("an entry needs an intent")
        raw_steps = d.get("steps")
        if not isinstance(raw_steps, list) or not raw_steps or len(raw_steps) > MAX_STEPS:
            raise AppMapError(f"an entry needs 1 to {MAX_STEPS} steps")
        aliases = [a for a in (d.get("aliases") or []) if isinstance(a, str) and a.strip()]
        stats = _new_stats()
        if isinstance(d.get("stats"), dict):
            stats.update({k: v for k, v in d["stats"].items() if k in stats and isinstance(v, (int, float))})
        return cls(d["intent"].strip(), [MapStep.from_dict(s) for s in raw_steps],
                   str(d.get("id") or ""), aliases, stats)


@dataclass
class AppMap:
    app: str
    entries: list[MapEntry] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def get(self, ref: str) -> MapEntry | None:
        """An entry by id or exact intent."""
        ref_l = ref.strip().lower()
        for e in self.entries:
            if e.id == _slug(ref) or e.intent.lower() == ref_l or ref_l in (a.lower() for a in e.aliases):
                return e
        return None

    def to_yaml(self) -> str:
        return yaml.safe_dump({"app": self.app, "version": VERSION,
                               "entries": [e.to_dict() for e in self.entries]},
                              sort_keys=False, allow_unicode=True, width=120)

    @classmethod
    def from_yaml(cls, text: str, app: str = "") -> "AppMap":
        """Parse a map file; bad entries are skipped and listed in ``errors``."""
        try:
            raw = yaml.safe_load(text) or {}
        except yaml.YAMLError as e:
            raise AppMapError(f"not valid YAML: {e}") from e
        if not isinstance(raw, dict):
            raise AppMapError("a map file is a mapping with app and entries")
        version = raw.get("version", VERSION)
        if type(version) is not int or version > VERSION:
            raise AppMapError(f"map version {version!r} is newer than this build understands")
        m = cls(str(raw.get("app") or app))
        for i, item in enumerate(raw.get("entries") or [], 1):
            try:
                m.entries.append(MapEntry.from_dict(item))
            except AppMapError as e:
                m.errors.append(f"entry {i}: {e}")
        return m


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "entry"


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """One writer at a time (voice runtime and a terminal can both change maps)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_name(path.name + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        except ImportError:
            pass
        yield
    finally:
        os.close(fd)


def _write_atomic(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def load_map(app: str) -> AppMap:
    """The map for ``app`` (empty when there is none or the file is unreadable)."""
    path = map_path(app)
    if not path.exists():
        return AppMap(app)
    try:
        m = AppMap.from_yaml(path.read_text(encoding="utf-8"), app)
    except (OSError, AppMapError) as e:
        log.warning("ignoring app map %s: %s", path, e)
        return AppMap(app, errors=[str(e)])
    for err in m.errors:
        log.warning("app map %s: %s", path, err)
    return m


def save_map(m: AppMap) -> Path:
    path = map_path(m.app)
    if not m.entries:
        path.unlink(missing_ok=True)
        return path
    _write_atomic(path, m.to_yaml())
    return path


def list_maps() -> list[AppMap]:
    out = []
    for p in sorted(maps_dir().glob("*.yaml")):
        try:
            out.append(AppMap.from_yaml(p.read_text(encoding="utf-8"), p.stem))
        except (OSError, AppMapError) as e:
            log.warning("bad app map %s: %s", p, e)
    return out


def _maps_for(app: str | None) -> list[AppMap]:
    """Maps whose app matches ``app`` (all maps when app is None)."""
    if app is None:
        return list_maps()
    direct = load_map(app)
    if direct.entries:
        return [direct]
    return [m for m in list_maps() if same_app(m.app, app)]


def find_entry(ref: str, app: str | None = None) -> tuple[AppMap, MapEntry] | None:
    """An entry by id, exact intent or alias; then the best fuzzy intent."""
    maps = _maps_for(app)
    for m in maps:
        e = m.get(ref)
        if e:
            return m, e
    try:
        from rapidfuzz import fuzz
    except ImportError:  # pragma: no cover - rapidfuzz is a core dependency
        return None
    best: tuple[float, AppMap, MapEntry] | None = None
    for m in maps:
        for e in m.entries:
            score = max(fuzz.token_set_ratio(ref.lower(), t.lower()) for t in e.templates)
            if score >= 80 and (best is None or score > best[0]):
                best = (score, m, e)
    return (best[1], best[2]) if best else None


def forget(app: str, ref: str | None = None) -> int:
    """Forget one entry (by id/intent) or the whole map for ``app``; returns how many went."""
    path = map_path(app)
    with _locked(path):
        m = load_map(app)
        if ref is None:
            n = len(m.entries)
            path.unlink(missing_ok=True)
            return n
        e = m.get(ref)
        if e is None:
            return 0
        m.entries.remove(e)
        save_map(m)
        return 1


# ---------------------------------------------------------------------------
# Intents, slots and matching
# ---------------------------------------------------------------------------


def normalise_utterance(text: str) -> str:
    """Strip wake words, politeness and end punctuation; case is kept for slot values."""
    t = re.sub(r"\s+", " ", (text or "").strip())
    t = re.sub(r"^[\s,.!?]+|[\s\"“”!?.,;:]+$", "", t)
    t = _PREFIX.sub("", t, count=1)
    t = _SUFFIX.sub("", t)
    return t.strip(" ,.!?")


_TOKEN = re.compile(r"\{[a-z][a-z0-9_]*\}|[^\s{}]+")


def _tokens(text: str) -> list[str]:
    out = []
    for tok in _TOKEN.findall(text):
        if not SLOT_RE.fullmatch(tok):
            tok = tok.strip(".,;:!?\"“”()")
        if tok:
            out.append(tok)
    return out


def _stem(w: str) -> str:
    w = w.lower().strip("'")
    for suf, n in (("ing", 5), ("ed", 4), ("es", 4), ("s", 3)):
        if len(w) > n and w.endswith(suf) and not w.endswith("ss"):
            return w[: -len(suf)]
    return w


def _word_sim(a: str, b: str) -> float:
    la, lb = a.lower(), b.lower()
    if la == lb:
        return 1.0
    if _stem(la) == _stem(lb):
        return 0.95
    if min(len(la), len(lb)) < 4:
        return 0.0
    from rapidfuzz import fuzz

    return fuzz.ratio(la, lb) / 100.0


def align(template: str, utterance: str) -> tuple[float, dict[str, str]] | None:
    """Align an intent template with an utterance; returns (score 0..1, slot values).

    A small dynamic program: literal words must match (fuzzily, so "emails"
    matches "email"), filler words may be added or dropped cheaply, every slot
    takes one to MAX_SLOT_TOKENS words. Score is the matched share of the
    template's literal words minus penalties for extra words.
    """
    t = _tokens(template)
    u = _tokens(normalise_utterance(utterance))
    literals = [w for w in t if not SLOT_RE.fullmatch(w)]
    if not literals or not u or len(u) > MAX_UTTERANCE_TOKENS:
        return None
    n_t, n_u = len(t), len(u)
    neg = float("-inf")

    def extra_cost(word: str) -> float:
        return 0.15 if word.lower() in FILLER else 0.6

    @lru_cache(maxsize=None)
    def best(i: int, j: int) -> tuple[float, tuple[tuple[str, str], ...]]:
        if i == n_t:
            return -sum(extra_cost(w) for w in u[j:]), ()
        tok = t[i]
        slot = SLOT_RE.fullmatch(tok)
        options: list[tuple[float, tuple[tuple[str, str], ...]]] = []
        if slot:
            for k in range(j + 1, min(n_u, j + MAX_SLOT_TOKENS) + 1):
                s, sl = best(i + 1, k)
                if s > neg:
                    options.append((s, ((slot.group(1), " ".join(u[j:k])), *sl)))
            return max(options, key=lambda o: o[0]) if options else (neg, ())
        if j < n_u:
            sim = _word_sim(tok, u[j])
            if sim >= 0.8:
                s, sl = best(i + 1, j + 1)
                options.append((s + sim, sl))
            s, sl = best(i, j + 1)
            options.append((s - extra_cost(u[j]), sl))
        s, sl = best(i + 1, j)  # the user left this word out
        options.append((s + (0.7 if tok.lower() in FILLER else 0.0), sl))
        return max(options, key=lambda o: o[0])

    score, slots = best(0, 0)
    best.cache_clear()
    if score == neg:
        return None
    values: dict[str, str] = {}
    for name, value in slots:
        value = value.strip(" ,.;:!?\"“”")
        if not value:
            return None
        values.setdefault(name, value)
    return max(0.0, min(1.0, score / len(literals))), values


@dataclass
class ReplayPlan:
    """A matched entry with its slot values and how sure the match is."""

    app: str
    entry: MapEntry
    slots: dict[str, str]
    confidence: float
    template: str = ""

    def steps(self) -> list[MapStep]:
        return list(self.entry.steps)

    def describe(self) -> str:
        lines = [f"{self.entry.intent} in {self.app} (confidence {self.confidence:.2f})"]
        lines += [f"  {i}. {s.describe(self.slots)}" for i, s in enumerate(self.entry.steps, 1)]
        return "\n".join(lines)


def fill(text: str, slots: dict[str, str] | None) -> str:
    """Put slot values into ``text``; unknown {names} are left alone."""
    if not slots:
        return text
    return SLOT_RE.sub(lambda m: slots.get(m.group(1), m.group(0)), text)


def _slot_values_ok(values: dict[str, str]) -> bool:
    from incanta.memory.store import redact

    return all(0 < len(v) <= 200 and v.isprintable() and redact(v) == v for v in values.values())


def match_plan(utterance: str, app: str | None, *, maps: Sequence[AppMap] | None = None,
               min_confidence: float | None = None) -> ReplayPlan | None:
    """The best replayable entry for what the user said in ``app``, or None.

    Never guesses: below ``appmaps.min_confidence`` (0.82) the planner runs
    instead. Entries that failed DISABLE_AFTER_FAILS times in a row are
    skipped until the planner heals them.
    """
    if not enabled() or not utterance or not app:
        return None
    floor = float(min_confidence if min_confidence is not None else _cfg("min_confidence", 0.82))
    pool = list(maps) if maps is not None else _maps_for(app)
    best: ReplayPlan | None = None
    for m in pool:
        if not same_app(m.app, app):
            continue
        for e in m.entries:
            if e.disabled:
                continue
            for template in e.templates:
                hit = align(template, utterance)
                if hit is None:
                    continue
                score, values = hit
                if set(values) != set(SLOT_RE.findall(template)) or not _slot_values_ok(values):
                    continue
                conf = score * (0.9 if e.low_confidence else 1.0) * (0.92 ** int(e.stats.get("streak_fails", 0)))
                if conf >= floor and (best is None or conf > best.confidence):
                    best = ReplayPlan(m.app, e, values, round(conf, 3), template)
    return best


# ---------------------------------------------------------------------------
# Locating elements again
# ---------------------------------------------------------------------------


def role_norm(role: str | None) -> str:
    r = re.sub(r"[_\-]+", " ", (role or "").strip().lower())
    return ROLE_SYNONYMS.get(r, r)


def name_norm(name: str | None) -> str:
    """Names compare without case, spacing, trailing ellipses or unread counts ("Inbox (3)")."""
    n = re.sub(r"\s+", " ", (name or "").strip().lower())
    n = re.sub(r"\s*\(\d+\)$", "", n)
    return n.rstrip(".…: ").strip()


def name_score(want: str, have: str) -> float:
    a, b = name_norm(want), name_norm(have)
    if a == b:
        return 1.0
    if not a or not b or min(len(a), len(b)) < 3:
        return 0.0
    from rapidfuzz import fuzz

    return fuzz.ratio(a, b) / 100.0


def _ref(el: Any) -> str:
    return f"{role_norm(getattr(el, 'role', ''))}:{name_norm(getattr(el, 'name', ''))}"


def ancestors(el: Any, table: Any, limit: int = ANCESTOR_DEPTH) -> tuple[str, ...]:
    """Ancestor chain of ``el`` as "role:name", nearest first.

    Uses ``el.path`` when it carries (role, name) pairs or "role:name" strings,
    the table's elements whose index path is a prefix of ``el.path`` when it is
    an index path, and otherwise the named containers whose rect holds ``el``.
    """
    path = tuple(getattr(el, "path", ()) or ())
    named: list[str] = []
    for p in path[:-1] if path else ():
        if isinstance(p, (tuple, list)) and len(p) == 2 and all(isinstance(x, str) for x in p):
            named.append(f"{role_norm(p[0])}:{name_norm(p[1])}")
        elif isinstance(p, str) and ":" in p:
            r, n = p.split(":", 1)
            named.append(f"{role_norm(r)}:{name_norm(n)}")
    if named:
        return tuple(x for x in reversed(named) if not x.endswith(":"))[:limit]
    elements = list(getattr(table, "elements", ()) or ())
    if path and all(isinstance(p, int) for p in path):
        prefixes = [o for o in elements if o is not el and _is_prefix(getattr(o, "path", ()), path)]
        prefixes.sort(key=lambda o: -len(tuple(getattr(o, "path", ()))))
        return tuple(_ref(o) for o in prefixes if name_norm(getattr(o, "name", "")))[:limit]
    rect = getattr(el, "rect", None)
    if not rect:
        return ()
    holders = [o for o in elements if o is not el and role_norm(getattr(o, "role", "")) in CONTAINER_ROLES
               and name_norm(getattr(o, "name", "")) and _contains(getattr(o, "rect", None), rect)]
    holders.sort(key=lambda o: o.rect[2] * o.rect[3])
    return tuple(_ref(o) for o in holders)[:limit]


def _is_prefix(a: Sequence[Any], b: Sequence[Any]) -> bool:
    a, b = tuple(a or ()), tuple(b or ())
    return 0 < len(a) < len(b) and b[: len(a)] == a and all(isinstance(x, int) for x in a)


def _contains(outer: Any, inner: Any) -> bool:
    if not outer or not inner:
        return False
    ox, oy, ow, oh = outer
    ix, iy, iw, ih = inner
    return (ox <= ix and oy <= iy and ix + iw <= ox + ow and iy + ih <= oy + oh
            and ow * oh > iw * ih)


def _same(el: Any, role: str, name: str) -> bool:
    return role_norm(el.role) == role and name_norm(el.name) == name


def locate(table: Any, loc: Locator, slots: dict[str, str] | None = None) -> tuple[Any | None, float, str]:
    """Find ``loc`` in an element table: (element, score, reason).

    Role must match; the name must be near-identical; the ancestor chain
    breaks ties; the recorded index picks among true duplicates. Two equally
    good candidates and no index is a miss ("ambiguous"), never a coin toss.
    """
    role = role_norm(loc.role)
    want = fill(loc.name, slots)
    elements = list(getattr(table, "elements", ()) or ())
    scored: list[tuple[float, int, Any]] = []
    for order, el in enumerate(elements):
        if role_norm(getattr(el, "role", "")) != role:
            continue
        ns = name_score(want, getattr(el, "name", ""))
        if ns < 0.85:
            continue
        score = ns
        if loc.within:
            chain = ancestors(el, table)
            hits = sum(1 for w in loc.within if _chain_has(chain, w))
            score = 0.75 * ns + 0.25 * hits / len(loc.within)
        scored.append((score, order, el))
    if not scored:
        return None, 0.0, f"not_found: {loc.describe()}"
    top = max(s for s, _, _ in scored)
    ties = [el for s, _, el in sorted(scored, key=lambda x: x[1]) if s >= top - 0.02]
    if len(ties) == 1:
        return ties[0], top, "ok"
    if loc.index is not None:
        same = [el for el in elements if _same(el, role, name_norm(want))]
        if loc.index < len(same) and same[loc.index] in ties:
            return same[loc.index], top, "ok"
    return None, top, f"ambiguous: {len(ties)} matches for {loc.describe()}"


def _chain_has(chain: Sequence[str], want: str) -> bool:
    r, _, n = want.partition(":")
    key = f"{role_norm(r)}:{name_norm(n)}"
    return any(c == key or (c.split(":", 1)[0] == key.split(":", 1)[0]
                            and name_score(c.split(":", 1)[1], key.split(":", 1)[1]) >= 0.85) for c in chain)


def locator_for(el: Any, table: Any, slots: dict[str, str] | None = None) -> Locator:
    """A locator that finds ``el`` again; slot values in its name become {slot}."""
    role = role_norm(getattr(el, "role", "")) or "unknown"
    raw = str(getattr(el, "name", "") or "")
    name = raw
    for slot, value in (slots or {}).items():
        if value and name_norm(raw) == name_norm(value):
            name = "{" + slot + "}"
            break
    elements = list(getattr(table, "elements", ()) or ()) if table is not None else []
    same = [o for o in elements if _same(o, role, name_norm(raw))]
    index = same.index(el) if len(same) > 1 and el in same else None
    within = ancestors(el, table)
    return Locator(role, name, within, index)


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------


@dataclass
class ExecutedStep:
    """One step the agent (or the user, in teach mode) actually did, as fed to ``record_success``.

    action:  press | focus | type | set | keys | click
    element: the ``incanta.perception.elements.Element`` it acted on (None for keys,
             typing into whatever has focus, or a pixel click)
    table:   the ``ElementTable`` that element came from (gives index and ancestors)
    text:    typed or set text, as typed (slots are inferred from the task)
    keys:    key combo for ``keys`` ("ctrl+l", "Return")
    point:   screen pixel of a click that had no element (last resort)
    window:  (x, y, width, height) of the window at that moment, for ``point``
    """

    action: str
    element: Any = None
    table: Any = None
    text: str | None = None
    keys: str | None = None
    point: tuple[int, int] | None = None
    window: tuple[int, int, int, int] | None = None


_COMMAND_ACTIONS = {
    "click": "press", "press": "press", "tap": "press", "activate": "press", "open": "press",
    "focus": "focus", "type": "type", "fill": "type", "set": "set", "select": "set",
    "key": "keys", "keys": "keys", "hotkey": "keys", "shortcut": "keys",
}


def executed_from_command(cmd: Any, table: Any = None) -> ExecutedStep | None:
    """Best-effort ExecutedStep from a line command (``Command(verb, args, raw)``).

    Accepts args as a dict ({"id": 12, "text": ".."}) or a sequence ([12, ".."]).
    Returns None for verbs that are not UI steps (scroll, wait, done, ...).
    """
    verb = str(getattr(cmd, "verb", "") or "").lower()
    action = _COMMAND_ACTIONS.get(verb)
    if action is None:
        return None
    args = getattr(cmd, "args", None)
    if isinstance(args, dict):
        el_id = args.get("id", args.get("el", args.get("element")))
        text = args.get("text", args.get("value"))
        keys = args.get("keys", args.get("combo", args.get("key")))
    else:
        seq = list(args or [])
        el_id = next((a for a in seq if isinstance(a, int) and not isinstance(a, bool)), None)
        strs = [a for a in seq if isinstance(a, str)]
        text = strs[0] if strs else None
        keys = strs[0] if strs else None
    if action == "keys":
        return ExecutedStep("keys", keys=str(keys)) if keys else None
    el = table.get(int(el_id)) if table is not None and el_id is not None else None
    if action in ("press", "focus") and el is None:
        return None
    return ExecutedStep(action, element=el, table=table, text=None if text is None else str(text))


def infer_slots(task: str, texts: Iterable[str]) -> dict[str, str]:
    """Typed values that also appear in the request become named slots.

    "search for cats" + typed "cats" → {"query": "cats"}: the next "search for
    dogs" replays with "dogs". The slot name comes from the word before it.
    """
    utter = normalise_utterance(task)
    low = utter.lower()
    out: dict[str, str] = {}
    for text in texts:
        value = (text or "").strip()
        if not value or len(value) > 200 or value in out.values():
            continue
        m = re.search(rf"(?<!\w){re.escape(value.lower())}(?!\w)", low)
        if not m:
            continue
        original = utter[m.start():m.end()]
        before = re.findall(r"[a-z']+", low[: m.start()])[-2:]
        name = "text"
        for words, hint in _SLOT_HINTS:
            if before and before[-1] in words:
                name = hint
                break
        base, n = name, 2
        while name in out:
            name, n = f"{base}{n}", n + 1
        out[name] = original
    return out


def template_from(task: str, slots: dict[str, str]) -> str:
    """The request with slot values replaced by {slot}, lower-cased."""
    t = normalise_utterance(task)
    for name, value in sorted(slots.items(), key=lambda kv: -len(kv[1])):
        t = re.sub(rf"(?<!\w){re.escape(value)}(?!\w)", "{" + name + "}", t, count=1, flags=re.IGNORECASE)
    parts = re.split(r"(\{[a-z][a-z0-9_]*\})", t)
    return "".join(p if SLOT_RE.fullmatch(p) else p.lower() for p in parts).strip()


def _template_text(text: str, slots: dict[str, str]) -> str:
    for name, value in sorted(slots.items(), key=lambda kv: -len(kv[1])):
        if value:
            text = re.sub(re.escape(value), "{" + name + "}", text, flags=re.IGNORECASE)
    return text


def _is_secret_field(el: Any) -> bool:
    role = role_norm(getattr(el, "role", ""))
    states = {str(s).lower() for s in (getattr(el, "states", ()) or ())}
    return "password" in role or "password" in states or "protected" in states


def _to_map_step(ex: ExecutedStep, slots: dict[str, str]) -> MapStep | None:
    action = ex.action.lower()
    if action == "keys":
        return MapStep("keys", keys=(ex.keys or "").strip()) if (ex.keys or "").strip() else None
    target = locator_for(ex.element, ex.table, slots) if ex.element is not None else None
    if action in ("type", "set"):
        if ex.text is None or len(ex.text) > MAX_TEXT:
            return None
        return MapStep(action, target=target, text=_template_text(ex.text, slots))
    if action == "click" and target is None and ex.point is not None:
        if ex.table is not None and hasattr(ex.table, "at"):
            hit = ex.table.at(*ex.point)
            if hit is not None:
                return MapStep("press", target=locator_for(hit, ex.table, slots))
        if ex.window and ex.window[2] > 0 and ex.window[3] > 0:
            wx, wy, ww, wh = ex.window
            rx, ry = (ex.point[0] - wx) / ww, (ex.point[1] - wy) / wh
            if 0 <= rx <= 1 and 0 <= ry <= 1:
                return MapStep("click_at", at=(rx, ry), low_confidence=True)
        return None
    if action in ("press", "click", "focus") and target is not None:
        return MapStep("focus" if action == "focus" else "press", target=target)
    return None


def build_entry(task: str, executed: Sequence[ExecutedStep], slots: dict[str, str] | None = None) -> MapEntry | None:
    """Turn a finished task into a map entry, or None when it should not be kept.

    Refused: password fields, typed text that looks like a secret, a step that
    cannot be located again, tasks with no literal words to match on.
    """
    from incanta.memory.store import redact

    if not task or not executed or len(executed) > MAX_STEPS:
        return None
    for ex in executed:
        if ex.element is not None and _is_secret_field(ex.element):
            return None
        if ex.text and redact(ex.text) != ex.text:
            return None
    if redact(task) != task:
        return None
    if slots is None:
        slots = infer_slots(task, [ex.text for ex in executed if ex.text])
    intent = template_from(task, slots)
    if not [w for w in _tokens(intent) if not SLOT_RE.fullmatch(w)]:
        return None
    steps = []
    for ex in executed:
        step = _to_map_step(ex, slots)
        if step is None:
            return None
        steps.append(step)
    return MapEntry(intent, steps)


def _slot_order(steps: Sequence[MapStep]) -> list[str]:
    order: list[str] = []
    for name in SLOT_RE.findall(yaml.safe_dump([s.to_dict() for s in steps], sort_keys=True)):
        if name not in order:
            order.append(name)
    return order


def _canon(steps: Sequence[MapStep]) -> str:
    """Steps as text with slot names replaced by their position, so {query} == {text}."""
    order = _slot_order(steps)
    text = yaml.safe_dump([s.to_dict() for s in steps], sort_keys=True)
    return SLOT_RE.sub(lambda m: "{%d}" % order.index(m.group(1)), text)


def _rename_slots(intent: str, src: Sequence[MapStep], dst: Sequence[MapStep]) -> str:
    """Rename the slots in ``intent`` (named after ``src``) to the names ``dst`` uses."""
    mapping = dict(zip(_slot_order(src), _slot_order(dst)))
    return SLOT_RE.sub(lambda m: "{" + mapping.get(m.group(1), m.group(1)) + "}", intent)


def record_success(task: str, app: str, executed: Sequence[ExecutedStep], *,
                   slots: dict[str, str] | None = None,
                   heal: "ReplayPlan | MapEntry | None" = None,
                   bus: Any = None) -> MapEntry | None:
    """Remember how a screen task was done in ``app`` so it replays with no model call.

    Call after the task succeeded, with every UI step in order. Pass ``heal``
    (the plan whose replay broke) after the planner finished it: the entry
    keeps its id, intent and aliases and gets the new steps. A new request
    that did exactly the same steps as an existing entry becomes an alias.
    Returns the stored entry, or None when nothing was recorded.
    """
    if not enabled() or not bool(_cfg("record", True)) or not app:
        return None
    if heal is not None and slots is None and isinstance(heal, ReplayPlan):
        slots = dict(heal.slots)
    entry = build_entry(task, executed, slots)
    if entry is None:
        log.debug("not recording %r in %s", task, app)
        return None
    path = map_path(app)
    with _locked(path):
        m = load_map(app)
        m.app = m.app or app
        target = heal.entry if isinstance(heal, ReplayPlan) else heal
        stored = m.get(target.id) if target is not None else None
        kind = "healed"
        if stored is not None:
            stored.steps = entry.steps
            stored.stats["healed"] = int(stored.stats.get("healed", 0)) + 1
            stored.stats["streak_fails"] = 0
            if entry.intent != stored.intent and entry.intent not in stored.aliases:
                stored.aliases.append(entry.intent)
        elif (stored := m.get(entry.intent)) is not None:
            kind = "updated"
            stored.steps = entry.steps
            stored.stats["streak_fails"] = 0
        elif (stored := next((e for e in m.entries if _canon(e.steps) == _canon(entry.steps)
                              and len(e.slots) == len(entry.slots)), None)) is not None:
            kind = "alias"
            alias = _rename_slots(entry.intent, entry.steps, stored.steps)
            if alias != stored.intent and alias not in stored.aliases:
                stored.aliases.append(alias)
        else:
            kind = "new"
            stored = entry
            while m.get(stored.id) is not None:
                stored.id += "-2"
            m.entries.append(stored)
            _evict(m)
        stored.stats["ok"] = int(stored.stats.get("ok", 0)) + 1
        stored.stats["last_used"] = int(time.time())
        save_map(m)
    _emit(bus, "appmap_recorded", app=app, intent=stored.intent, id=stored.id, change=kind, steps=len(stored.steps))
    return stored


def _evict(m: AppMap) -> None:
    cap = int(_cfg("max_entries", MAX_ENTRIES))
    if len(m.entries) <= cap:
        return
    m.entries.sort(key=lambda e: (int(e.stats.get("ok", 0)) - 2 * int(e.stats.get("streak_fails", 0)),
                                  int(e.stats.get("last_used", 0))), reverse=True)
    del m.entries[cap:]


def _note_outcome(plan: ReplayPlan, ok: bool) -> None:
    path = map_path(plan.app)
    with _locked(path):
        m = load_map(plan.app)
        e = m.get(plan.entry.id)
        if e is None:
            return
        e.stats["uses"] = int(e.stats.get("uses", 0)) + 1
        e.stats["last_used"] = int(time.time())
        if ok:
            e.stats["ok"] = int(e.stats.get("ok", 0)) + 1
            e.stats["streak_fails"] = 0
        else:
            e.stats["fails"] = int(e.stats.get("fails", 0)) + 1
            e.stats["streak_fails"] = int(e.stats.get("streak_fails", 0)) + 1
        save_map(m)


def _emit(bus: Any, kind: str, **data: Any) -> None:
    try:
        if bus is None:
            from incanta.core.events import BUS as bus  # noqa: N811
        bus.emit(kind, **data)
    except Exception:  # noqa: BLE001 - telemetry must never break a task
        log.debug("could not emit %s", kind, exc_info=True)


# ---------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------


@dataclass
class StepReport:
    index: int
    description: str
    ok: bool
    reason: str = ""
    elapsed_ms: int = 0


@dataclass
class ReplayOutcome:
    ok: bool
    plan: ReplayPlan
    reports: list[StepReport] = field(default_factory=list)
    executed: list[ExecutedStep] = field(default_factory=list)
    failed_at: int | None = None     # 1-based step that stopped the replay
    reason: str = ""
    elapsed_ms: int = 0

    def summary(self) -> str:
        done = sum(1 for r in self.reports if r.ok)
        if self.ok:
            return f"Replayed '{self.plan.entry.intent}' in {self.plan.app}: {done} steps, {self.elapsed_ms} ms."
        return f"Replay of '{self.plan.entry.intent}' stopped at step {self.failed_at}: {self.reason}."

    def handoff(self) -> str:
        """What the planner needs to finish the task from where the replay stopped."""
        lines = [f"A saved path for '{self.plan.entry.intent}' in {self.plan.app} was replayed"
                 f" with {self.plan.slots or 'no slots'}."]
        done = [r for r in self.reports if r.ok]
        if done:
            lines.append("Already done (do not repeat):")
            lines += [f"  {r.index}. {r.description}" for r in done]
        if self.failed_at is not None:
            lines.append(f"Stopped at step {self.failed_at}: {self.reason}.")
            rest = self.plan.entry.steps[self.failed_at - 1:]
            if rest:
                lines.append("Steps that were still planned (the screen may differ now):")
                lines += [f"  {self.failed_at + i}. {s.describe(self.plan.slots)}" for i, s in enumerate(rest)]
        lines.append("Look at the screen and finish the task.")
        return "\n".join(lines)


KeysFn = Callable[[Any, str], Awaitable[bool]]
TypeFn = Callable[[Any, str], Awaitable[bool]]


async def _registry_keys(ctx: Any, keys: str) -> bool:
    from incanta.core.tools import REGISTRY

    return (await REGISTRY.call("press_keys", {"keys": keys}, ctx)).ok


async def _registry_type(ctx: Any, text: str) -> bool:
    from incanta.core.tools import REGISTRY

    return (await REGISTRY.call("type_text", {"text": text}, ctx)).ok


def _active_window_rect() -> tuple[int, int, int, int] | None:
    try:
        from incanta.desktop import get_desktop

        w = get_desktop().active_window()
        return (w.x, w.y, w.width, w.height) if w and w.width and w.height else None
    except Exception:  # noqa: BLE001
        return None


def _verdict_kind(v: Any) -> str:
    """Read a safety Verdict without depending on its exact field name."""
    for attr in ("decision", "verdict", "action", "kind", "value"):
        val = getattr(v, attr, None)
        if val is not None:
            text = str(getattr(val, "value", val)).lower()
            for kind in ("deny", "confirm", "allow"):
                if kind in text:
                    return kind
    text = str(v[0] if isinstance(v, (tuple, list)) and v else v).lower()
    return next((k for k in ("deny", "confirm", "allow") if k in text), "allow")


async def _gate_check(gate: Any, ctx: Any, step: MapStep, slots: dict[str, str], target: Any) -> tuple[bool, str]:
    """Pass one step through the safety gate; "confirm" asks the user. (ok, reason)."""
    if gate is None:
        return True, ""
    call = {"name": f"ui_{step.action}", "args": {
        "role": getattr(target, "role", None), "name": getattr(target, "name", None),
        "text": fill(step.text or "", slots) or None, "keys": step.keys}, "origin": "appmap"}
    try:
        verdict = gate.check(call, ctx, target)
        if asyncio.iscoroutine(verdict):
            verdict = await verdict
    except Exception as e:  # noqa: BLE001 - a broken gate blocks rather than allows
        return False, f"safety check failed: {e}"
    kind = _verdict_kind(verdict)
    reason = str(getattr(verdict, "reason", "") or "")
    if kind == "deny":
        return False, f"blocked by safety: {reason or 'denied'}"
    if kind == "confirm":
        from incanta.core.tools import PermissionDenied, Risk

        try:
            await ctx.require(Risk.MEDIUM, reason or step.describe(slots), tool="appmap")
        except PermissionDenied:
            return False, "user declined"
    return True, ""


def _load_default(module: str) -> Any:
    try:
        import importlib

        return importlib.import_module(module)
    except ImportError:
        return None


async def _settle(settle: Any, ctx: Any, since: float, timeout: float) -> None:
    if settle is not None and hasattr(settle, "wait_settle"):
        try:
            await settle.wait_settle(ctx, since=since, timeout=timeout)
            return
        except Exception:  # noqa: BLE001
            log.debug("wait_settle failed; short pause instead", exc_info=True)
    await asyncio.sleep(0.12)


async def replay(ctx: Any, plan: ReplayPlan, *, elements: Any = None, settle: Any = None, gate: Any = "auto",
                 keys_fn: KeysFn | None = None, type_fn: TypeFn | None = None,
                 window_rect: Callable[[], tuple[int, int, int, int] | None] | None = None,
                 settle_timeout: float | None = None, record_outcome: bool = True) -> ReplayOutcome:
    """Run a plan step by step, re-checking every element; stop at the first mismatch.

    ``elements``/``settle``/``gate`` default to ``incanta.perception.elements``,
    ``incanta.perception.settle`` and ``incanta.safety.gate`` (imported lazily;
    tests pass fakes). A pixel step is only ever used to find the element under
    that point; nothing is clicked blind.
    """
    elements = elements if elements is not None else _load_default("incanta.perception.elements")
    settle = settle if settle is not None else _load_default("incanta.perception.settle")
    gate = _load_default("incanta.safety.gate") if gate == "auto" else gate
    keys_fn = keys_fn or _registry_keys
    type_fn = type_fn or _registry_type
    window_rect = window_rect or _active_window_rect
    timeout = float(settle_timeout if settle_timeout is not None else _cfg("settle_timeout", 2.0))
    out = ReplayOutcome(ok=False, plan=plan)
    started = time.monotonic()
    dry = bool(getattr(ctx, "dry_run", False))

    def stop(i: int, desc: str, reason: str, t0: float) -> ReplayOutcome:
        out.reports.append(StepReport(i, desc, False, reason, int((time.monotonic() - t0) * 1000)))
        out.failed_at, out.reason = i, reason
        return out

    for i, step in enumerate(plan.entry.steps, 1):
        t0 = time.monotonic()
        desc = step.describe(plan.slots)
        text = fill(step.text or "", plan.slots) if step.text is not None else None
        target = None
        table = None
        if step.action == "keys" or (step.action == "type" and step.target is None):
            ok, why = await _gate_check(gate, ctx, step, plan.slots, None)
            if not ok:
                return _finish(stop(i, desc, why, t0), started, ctx, record_outcome)
            if not dry:
                done = await (keys_fn(ctx, step.keys or "") if step.action == "keys" else type_fn(ctx, text or ""))
                if not done:
                    return _finish(stop(i, desc, "input failed", t0), started, ctx, record_outcome)
            out.executed.append(ExecutedStep(step.action, keys=step.keys, text=text))
        else:
            if elements is None:
                return _finish(stop(i, desc, "element reader unavailable", t0), started, ctx, record_outcome)
            try:
                table = await elements.snapshot(ctx)
            except Exception as e:  # noqa: BLE001
                return _finish(stop(i, desc, f"could not read the screen: {e}", t0), started, ctx, record_outcome)
            table_app = getattr(table, "app", "")
            if table_app and not same_app(table_app, plan.app):
                return _finish(stop(i, desc, f"wrong app focused ({table_app})", t0), started, ctx, record_outcome)
            if step.action == "click_at":
                rect = window_rect()
                if not rect or not step.at:
                    return _finish(stop(i, desc, "no window geometry for a pixel step", t0), started, ctx, record_outcome)
                x, y = int(rect[0] + step.at[0] * rect[2]), int(rect[1] + step.at[1] * rect[3])
                target = table.at(x, y) if hasattr(table, "at") else None
                why = "nothing under the recorded point"
            else:
                target, _score, why = locate(table, step.target, plan.slots) if step.target else (None, 0, "no target")
            if target is None:
                return _finish(stop(i, desc, why, t0), started, ctx, record_outcome)
            ok, why = await _gate_check(gate, ctx, step, plan.slots, target)
            if not ok:
                return _finish(stop(i, desc, why, t0), started, ctx, record_outcome)
            if not dry:
                act = "press" if step.action == "click_at" else step.action
                res = await elements.act(ctx, target.id, act, text if act in ("type", "set") else None)
                if not getattr(res, "ok", False):
                    return _finish(stop(i, desc, str(getattr(res, "reason", "") or "action failed"), t0),
                                   started, ctx, record_outcome)
            out.executed.append(ExecutedStep("press" if step.action == "click_at" else step.action,
                                             element=target, table=table, text=text))
        _emit(getattr(ctx, "bus", None), "appmap_step", app=plan.app, id=plan.entry.id, index=i, ok=True,
              action=step.action, t=time.monotonic())
        if not dry and i < len(plan.entry.steps):
            await _settle(settle, ctx, t0, timeout)
        out.reports.append(StepReport(i, ("[dry-run] " if dry else "") + desc, True,
                                      elapsed_ms=int((time.monotonic() - t0) * 1000)))
    out.ok = True
    return _finish(out, started, ctx, record_outcome)


def _finish(out: ReplayOutcome, started: float, ctx: Any, record_outcome: bool) -> ReplayOutcome:
    out.elapsed_ms = int((time.monotonic() - started) * 1000)
    if record_outcome and not getattr(ctx, "dry_run", False):
        try:
            _note_outcome(out.plan, out.ok)
        except Exception:  # noqa: BLE001
            log.debug("could not update map stats", exc_info=True)
    _emit(getattr(ctx, "bus", None), "appmap_replay", app=out.plan.app, intent=out.plan.entry.intent,
          id=out.plan.entry.id, ok=out.ok, steps=len(out.reports), failed_at=out.failed_at,
          reason=out.reason, elapsed_ms=out.elapsed_ms, confidence=out.plan.confidence)
    return out


def focused_app() -> str | None:
    """Window class of the focused window, or None."""
    try:
        from incanta.desktop import get_desktop

        w = get_desktop().active_window()
        return (w.app_id or None) if w else None
    except Exception:  # noqa: BLE001
        return None


async def try_replay(ctx: Any, utterance: str, app: str | None = None, **kw: Any) -> ReplayOutcome | None:
    """Fast path for the agent: match and replay, or None when no map fits.

    A returned outcome with ``ok=False`` means some steps may already be done:
    give ``outcome.handoff()`` to the planner, then call ``record_success(...,
    heal=outcome.plan)`` with ``outcome.executed`` plus the planner's steps.
    """
    app = app or focused_app()
    plan = match_plan(utterance, app)
    if plan is None:
        return None
    return await replay(ctx, plan, **kw)


def prompt_snippet(app: str | None = None, limit: int = 6) -> str:
    """Saved paths for the focused app, for the system prompt (a few short lines)."""
    app = app or focused_app()
    if not app or not enabled():
        return ""
    entries = [e for m in _maps_for(app) for e in m.entries if not e.disabled]
    entries.sort(key=lambda e: -int(e.stats.get("ok", 0)))
    if not entries:
        return ""
    lines = [f"- {e.intent} ({len(e.steps)} steps)" for e in entries[:limit]]
    return (f"Saved paths in {app} (replay_app_map runs one with no screen reading):\n" + "\n".join(lines))


# ---------------------------------------------------------------------------
# CLI: incanta maps ...
# ---------------------------------------------------------------------------

USAGE = """incanta maps list [APP] | show APP [ENTRY] | forget APP [ENTRY] | match APP "request" | path

  list     apps with saved paths (or the entries for one app)
  show     the YAML of one app's map, or one entry's steps
  forget   remove one entry, or the whole app map
  match    show which entry a request would replay, with slots and confidence (no actions)
  path     print the folder the maps are stored in
"""


def main(argv: list[str] | None = None) -> int:
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "maps":
        args.pop(0)
    cmd = args[0] if args else "list"
    if cmd in ("-h", "--help", "help"):
        print(USAGE)
        return 0
    if cmd == "path":
        print(maps_dir())
        return 0
    if cmd == "list":
        if len(args) > 1:
            maps = _maps_for(args[1])
            for m in maps:
                for e in m.entries:
                    st = e.stats
                    flag = " (disabled)" if e.disabled else ""
                    print(f"{e.id:32} {e.intent}  [{len(e.steps)} steps, {st.get('ok', 0)} ok,"
                          f" {st.get('fails', 0)} failed]{flag}")
            if not maps:
                print(f"No saved paths for {args[1]}.")
            return 0
        maps = list_maps()
        if not maps:
            print("No app maps yet. Incanta saves one every time it finishes a task on screen.")
        for m in maps:
            print(f"{m.app:32} {len(m.entries)} entries")
        return 0
    if len(args) < 2:
        print(USAGE)
        return 2
    app = args[1]
    if cmd == "show":
        if len(args) > 2:
            hit = find_entry(" ".join(args[2:]), app)
            if not hit:
                print(f"No entry '{' '.join(args[2:])}' for {app}.")
                return 1
            print(yaml.safe_dump(hit[1].to_dict(), sort_keys=False, allow_unicode=True))
            return 0
        path = map_path(app)
        if not path.exists():
            print(f"No map for {app}.")
            return 1
        print(path.read_text(encoding="utf-8"))
        return 0
    if cmd == "forget":
        n = forget(app, " ".join(args[2:]) if len(args) > 2 else None)
        print(f"Forgot {n} entr{'y' if n == 1 else 'ies'}." if n else "Nothing to forget.")
        return 0 if n else 1
    if cmd == "match" and len(args) > 2:
        plan = match_plan(" ".join(args[2:]), app)
        if plan is None:
            print("No saved path matches; the planner would handle it.")
            return 1
        print(plan.describe())
        if plan.slots:
            print("slots: " + ", ".join(f"{k}={v!r}" for k, v in plan.slots.items()))
        return 0
    print(USAGE)
    return 2
