"""Hybrid execution channels: send every intent to the cheapest way that works.

A screen agent does everything with pixels: look, click, look again. Most
desktop requests have a far cheaper route, so for each intent we rank:

  1. fast_path      deterministic grammar, no model call (~ms)
  2. system_api     one tool call: PipeWire, NetworkManager, BlueZ, MPRIS, compositor, files
  3. app_api        an app's own API: browser DevTools, URL schemes, D-Bus services
  4. accessibility  the element table: press / type by role and name, no pixels
  5. pixels         screenshot + vision + coordinates, the last resort

``plan_channels(intent, ctx)`` returns that ordered list for one request,
reordered by what worked before for the same app and intent (the
:class:`PreferenceStore`, a small JSON file in the data dir). The planner is
pure and fast (no I/O beyond reading that file once); it never calls a model.

:class:`ChannelLearner` fills the store from bus events (``transcript`` →
intent, ``tool_result`` → which channel the tool belongs to and whether it
worked), so learning needs no change to the agent loop.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from incanta.core.context import ToolContext
    from incanta.core.events import Event, EventBus
    from incanta.core.tools import ToolRegistry

log = logging.getLogger("incanta.channels")


class ChannelKind(str, Enum):
    FAST_PATH = "fast_path"
    SYSTEM_API = "system_api"
    APP_API = "app_api"
    ACCESSIBILITY = "accessibility"
    PIXELS = "pixels"


ORDER = list(ChannelKind)

# Typical end-to-end cost of one attempt (model time included), for ranking and the prompt.
EST_MS = {
    ChannelKind.FAST_PATH: 5,
    ChannelKind.SYSTEM_API: 1200,
    ChannelKind.APP_API: 1400,
    ChannelKind.ACCESSIBILITY: 2500,
    ChannelKind.PIXELS: 5000,
}

SYSTEM_CATEGORIES = {
    "audio", "media", "network", "bluetooth", "power", "display", "packages", "processes",
    "system", "files", "desktop", "reminders", "basics", "memory", "skills", "safety", "shell",
}
_A11Y_TOOLS = {"list_ui_elements", "click_element", "type_into", "read_screen_text", "wait_for_text"}
_PIXEL_TOOLS = {"look_at_screen", "show_marks", "click_mark", "take_screenshot", "click_at", "move_mouse", "drag"}
_APP_TOOLS = {"open_url", "reveal_file", "open_file", "browse_web"}
# Pure keyboard input works with any channel; it says nothing about which one helped.
_NEUTRAL_TOOLS = {"type_text", "press_keys", "paste_text", "scroll", "load_tools", "wait", "announce", "plan_route"}

_BROWSER_WORDS = re.compile(
    r"\b(tabs?|web ?page|page|website|site|url|link|browser|brave|chrome|chromium|firefox|vivaldi|"
    r"bookmark|youtube|gmail|google|github|reddit|[a-z0-9-]+\.(?:com|org|net|io|dev|in))\b", re.I)
_SCHEME_APPS = {
    "obsidian": "obsidian://", "spotify": "spotify:", "vs code": "vscode://", "vscode": "vscode://",
    "steam": "steam://", "zoom": "zoommtg://", "email": "mailto:", "mail": "mailto:", "discord": "discord://",
    "telegram": "tg://", "slack": "slack://", "notion": "notion://",
}
_FILE_WORDS = re.compile(r"\b(show|reveal|open|locate)\b.*\b(in (?:the )?(?:files|file manager|folder|finder|dolphin|nautilus))\b", re.I)
_STOP = {
    "a", "an", "the", "my", "me", "to", "in", "on", "of", "for", "and", "please", "this", "that", "it",
    "with", "from", "at", "is", "can", "you", "could", "would", "i", "want", "some", "up",
}


@dataclass(frozen=True)
class Channel:
    kind: ChannelKind
    reason: str
    tools: tuple[str, ...] = ()
    est_ms: int = 0
    learned: bool = False

    def line(self) -> str:
        tools = f" [{', '.join(self.tools[:6])}]" if self.tools else ""
        mark = " (worked before)" if self.learned else ""
        return f"{self.kind.value}{mark}: {self.reason}{tools}"


# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------


def intent_key(intent: str) -> str:
    """A coarse signature of a request, so "click Send" and "click send please" share history.

    Quoted text and numbers are dropped and only the first three content words
    are kept: specific enough to tell "open tab" from "close tab", loose enough
    to generalise across arguments.
    """
    from incanta.brain.router import normalise

    t = normalise(intent)
    t = re.sub(r"([\"']).*?\1", " ", t)
    t = re.sub(r"\d+", " ", t)
    words = [w for w in re.findall(r"[a-z][a-z'-]*", t) if w not in _STOP]
    return " ".join(words[:3])


def app_key(app: str | None) -> str:
    a = (app or "").strip().lower()
    a = re.sub(r"[-_ ](?:browser|stable|beta|nightly)$", "", a)
    return a.split(".")[-1] if "." in a and " " not in a else a or "*"


def active_app(ctx: "ToolContext | None") -> str | None:
    """The focused app as runtimes record it in ``ctx.state`` (no compositor call here)."""
    if ctx is None:
        return None
    for k in ("active_app", "app", "focused_app"):
        v = ctx.state.get(k)
        if v:
            return str(v)
    win = ctx.state.get("active_window")
    if isinstance(win, dict):
        return str(win.get("app") or win.get("class") or "") or None
    return None


# ---------------------------------------------------------------------------
# Preference store
# ---------------------------------------------------------------------------


def default_store_path() -> Path:
    from incanta.config import get_config

    return get_config().data_dir / "channels.json"


class PreferenceStore:
    """Per app + intent success counts for each channel, persisted as JSON."""

    MAX_KEYS = 500

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self._data: dict[str, dict[str, dict[str, float]]] | None = None
        self._lock = threading.Lock()

    def _load(self) -> dict[str, dict[str, dict[str, float]]]:
        if self._data is None:
            self._data = {}
            p = self.path
            if p is not None and p.exists():
                try:
                    raw = json.loads(p.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        self._data = raw
                except (OSError, ValueError):
                    log.warning("channel preferences unreadable; starting fresh")
        return self._data

    def _save(self) -> None:
        if self.path is None or self._data is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data, indent=1, sort_keys=True), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            log.debug("could not save channel preferences", exc_info=True)

    def record(self, app: str | None, intent: str, kind: ChannelKind | str, ok: bool, ms: float | None = None) -> None:
        kind = ChannelKind(kind)
        ikey = intent_key(intent)
        keys = [f"{app_key(app)}|{ikey}"] if ikey else []
        if app:
            keys.append(f"{app_key(app)}|*")
        with self._lock:
            data = self._load()
            now = time.time()
            for key in keys:
                slot = data.setdefault(key, {}).setdefault(kind.value, {"ok": 0, "fail": 0, "ms": 0.0, "at": now})
                slot["ok" if ok else "fail"] += 1
                if ok and ms is not None:
                    slot["ms"] = round(ms if not slot["ms"] else 0.7 * slot["ms"] + 0.3 * ms, 1)
                slot["at"] = now
            if len(data) > self.MAX_KEYS:
                oldest = sorted(data, key=lambda k: max((v.get("at", 0) for v in data[k].values()), default=0))
                for k in oldest[: len(data) - self.MAX_KEYS]:
                    data.pop(k, None)
            self._save()

    def stats(self, app: str | None, intent: str) -> dict[str, dict[str, float]]:
        data = self._load()
        exact = data.get(f"{app_key(app)}|{intent_key(intent)}")
        if exact:
            return exact
        return data.get(f"{app_key(app)}|*", {}) if app else {}

    @staticmethod
    def _rate(s: dict[str, float]) -> float:
        return (s.get("ok", 0) + 1) / (s.get("ok", 0) + s.get("fail", 0) + 2)

    def preferred(self, app: str | None, intent: str) -> ChannelKind | None:
        """The channel that worked best here (at least one success, ≥60% smoothed rate)."""
        best: tuple[float, float, ChannelKind] | None = None
        for kind, s in self.stats(app, intent).items():
            if s.get("ok", 0) < 1 or self._rate(s) < 0.6:
                continue
            try:
                k = ChannelKind(kind)
            except ValueError:
                continue
            cand = (self._rate(s), -(s.get("ms") or EST_MS[k]), k)
            if best is None or cand[:2] > best[:2]:
                best = cand
        return best[2] if best else None

    def failing(self, app: str | None, intent: str) -> set[ChannelKind]:
        out = set()
        for kind, s in self.stats(app, intent).items():
            if s.get("fail", 0) >= 2 and self._rate(s) < 0.34:
                try:
                    out.add(ChannelKind(kind))
                except ValueError:
                    pass
        return out


_STORE: PreferenceStore | None = None


def get_store() -> PreferenceStore:
    global _STORE
    if _STORE is None:
        try:
            _STORE = PreferenceStore(default_store_path())
        except Exception:  # noqa: BLE001 - no config: keep it in memory
            _STORE = PreferenceStore(None)
    return _STORE


def reset_store() -> None:
    global _STORE
    _STORE = None


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


def channel_of_tool(name: str, registry: "ToolRegistry | None" = None) -> ChannelKind | None:
    """Which channel a tool call belongs to (None for neutral tools like typing)."""
    if name in _NEUTRAL_TOOLS:
        return None
    if name == "run_steps":
        return ChannelKind.FAST_PATH
    if name in _A11Y_TOOLS:
        return ChannelKind.ACCESSIBILITY
    if name in _PIXEL_TOOLS:
        return ChannelKind.PIXELS
    if name in _APP_TOOLS or name.startswith("browser_") or name in ("open_uri", "app_interfaces"):
        return ChannelKind.APP_API
    if registry is None:
        from incanta.core.tools import REGISTRY as registry  # noqa: N811
    spec = registry.get(name)
    if spec is None:
        return None
    if spec.category == "apps":
        return ChannelKind.APP_API
    if spec.category in ("screen", "input"):
        return ChannelKind.ACCESSIBILITY if "element" in name else ChannelKind.PIXELS
    return ChannelKind.SYSTEM_API


def _system_tools(intent: str, registry: "ToolRegistry") -> tuple[str, ...]:
    from incanta.brain.toolselect import match_categories

    available = {t.category for t in registry.all(llm_only=True)}
    cats = match_categories(intent, available) & SYSTEM_CATEGORIES
    cats -= {"basics", "desktop", "shell"} if cats - {"basics", "desktop", "shell"} else set()
    if not cats:
        return ()
    return tuple(t.name for t in registry.all(categories=cats, llm_only=True))[:8]


def _app_channel(intent: str, app: str | None) -> Channel | None:
    low = intent.lower()
    a = app_key(app)
    browserish = a in ("brave", "chrome", "chromium", "google-chrome", "vivaldi", "msedge", "firefox") or bool(_BROWSER_WORDS.search(low))
    if browserish:
        try:
            from incanta.tools.apps import cached_endpoint

            live = cached_endpoint() is not None
        except Exception:  # noqa: BLE001
            live = False
        if live:
            return Channel(ChannelKind.APP_API, "the browser's DevTools port is open: drive tabs and page elements directly",
                           ("browser_tabs", "browser_open", "browser_switch_tab", "browser_click", "browser_fill", "browser_read_page"),
                           EST_MS[ChannelKind.APP_API])
        return Channel(ChannelKind.APP_API, "open pages by address; page control needs the DevTools port (browser_status)",
                       ("browser_open", "open_url", "browser_status"), EST_MS[ChannelKind.APP_API])
    for word, scheme in _SCHEME_APPS.items():
        if re.search(rf"\b{re.escape(word)}\b", low) or a == word.replace(" ", ""):
            return Channel(ChannelKind.APP_API, f"jump straight there with a {scheme} link", ("open_uri",),
                           EST_MS[ChannelKind.APP_API])
    if _FILE_WORDS.search(low):
        return Channel(ChannelKind.APP_API, "the file manager's D-Bus interface", ("reveal_file", "open_file"),
                       EST_MS[ChannelKind.APP_API])
    return None


def plan_channels(intent: str, ctx: "ToolContext | None" = None, *, app: str | None = None,
                  registry: "ToolRegistry | None" = None, store: PreferenceStore | None = None) -> list[Channel]:
    """Ordered channels to try for ``intent``: cheapest reliable first, learned winners promoted."""
    from incanta.brain.router import match_all

    if registry is None:
        from incanta.core.tools import REGISTRY as registry  # noqa: N811
    app = app or active_app(ctx)
    plan: list[Channel] = []

    hits = match_all(intent, registry)
    if hits:
        if hits[0].interrupt:
            return [Channel(ChannelKind.FAST_PATH, "stop request", (), EST_MS[ChannelKind.FAST_PATH])]
        plan.append(Channel(ChannelKind.FAST_PATH, "matches the built-in grammar", tuple(h.tool for h in hits),
                            EST_MS[ChannelKind.FAST_PATH]))

    sys_tools = _system_tools(intent, registry)
    if sys_tools:
        plan.append(Channel(ChannelKind.SYSTEM_API, "a system tool does this in one call", sys_tools,
                            EST_MS[ChannelKind.SYSTEM_API]))
    app_ch = _app_channel(intent, app)
    if app_ch is not None:
        plan.append(app_ch)
    plan.append(Channel(ChannelKind.ACCESSIBILITY, "find the control by role and name in the element table",
                        ("list_ui_elements", "click_element", "type_into"), EST_MS[ChannelKind.ACCESSIBILITY]))
    plan.append(Channel(ChannelKind.PIXELS, "last resort: screenshot, marks, click",
                        ("show_marks", "click_mark", "look_at_screen"), EST_MS[ChannelKind.PIXELS]))
    return _apply_learning(plan, intent, app, store if store is not None else get_store())


def _apply_learning(plan: list[Channel], intent: str, app: str | None, store: PreferenceStore) -> list[Channel]:
    try:
        best = store.preferred(app, intent)
        bad = store.failing(app, intent)
    except Exception:  # noqa: BLE001
        return plan
    if best is None and not bad:
        return plan
    head = [c for c in plan if c.kind is ChannelKind.FAST_PATH and c.kind not in bad]
    rest = [c for c in plan if c not in head]
    if best is not None:
        promoted = [c for c in rest if c.kind is best]
        if not promoted and best is not ChannelKind.FAST_PATH:
            promoted = [Channel(best, "worked here before", (), EST_MS[best])]
        promoted = [Channel(c.kind, c.reason, c.tools, c.est_ms, learned=True) for c in promoted]
        rest = promoted + [c for c in rest if c.kind is not best]
    good = [c for c in rest if c.kind not in bad]
    worse = [c for c in rest if c.kind in bad]
    return head + good + worse


def describe_plan(plan: list[Channel]) -> str:
    return "Try in this order:\n" + "\n".join(f"{i}. {c.line()}" for i, c in enumerate(plan, 1))


# ---------------------------------------------------------------------------
# Prompt guidance
# ---------------------------------------------------------------------------

PROMPT_SNIPPET = """Channels, cheapest first: 1) a system tool (audio, media, bluetooth, network, windows, files) in one call; 2) the app's own API (browser_* tools when the DevTools port is on, open_uri for app links like spotify: or obsidian://, reveal_file); 3) the element table (find and press controls by name); 4) pixels (screenshot, marks, click) only when nothing else can. Never click through a UI for something a tool does directly."""


def channel_hint(intent: str, ctx: "ToolContext | None" = None, *, app: str | None = None,
                 store: PreferenceStore | None = None, registry: "ToolRegistry | None" = None) -> str:
    """One short line for this turn's prompt: the first non-UI channel and anything learned."""
    try:
        plan = plan_channels(intent, ctx, app=app, store=store, registry=registry)
    except Exception:  # noqa: BLE001
        return ""
    first = next((c for c in plan if c.kind not in (ChannelKind.FAST_PATH,)), None)
    if first is None:
        return ""
    tools = f" ({', '.join(first.tools[:4])})" if first.tools else ""
    learned = " It worked here before." if first.learned else ""
    return f"Best channel for this request: {first.kind.value.replace('_', ' ')}{tools}.{learned}"[:240]


# ---------------------------------------------------------------------------
# Learning from bus events
# ---------------------------------------------------------------------------


@dataclass
class ChannelLearner:
    """Records which channel each tool call used and whether it worked."""

    bus: "EventBus"
    store: PreferenceStore = field(default_factory=get_store)
    app_fn: Callable[[], str | None] = lambda: None
    registry: Any = None
    intent: str = ""
    _unsub: Callable[[], None] | None = None

    def attach(self) -> "ChannelLearner":
        if self._unsub is None:
            self._unsub = self.bus.subscribe(self.on_event, {"transcript", "transcript_final", "tool_result"})
        return self

    def detach(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None

    def _read_only(self, name: str) -> bool:
        """Looking at things proves nothing about which channel got the job done."""
        reg = self.registry
        if reg is None:
            from incanta.core.tools import REGISTRY as reg  # noqa: N811
        spec = reg.get(name)
        return spec is not None and int(spec.risk) == 0

    def on_event(self, ev: "Event") -> None:
        d = ev.data
        if ev.kind in ("transcript", "transcript_final"):
            if ev.kind == "transcript" and (not d.get("final") or d.get("mode") == "dictation"):
                return
            self.intent = str(d.get("text") or "")
            return
        if ev.kind != "tool_result" or not self.intent:
            return
        name = str(d.get("name") or "")
        out = str(d.get("output") or "")
        if out.startswith(("Cancelled", "[dry-run]")):
            return
        kind = channel_of_tool(name, self.registry)
        if kind is None or (kind is not ChannelKind.FAST_PATH and self._read_only(name)):
            return
        try:
            app = self.app_fn()
        except Exception:  # noqa: BLE001
            app = None
        elapsed = d.get("elapsed")
        ms = float(elapsed) * 1000.0 if isinstance(elapsed, (int, float)) else None
        self.store.record(app, self.intent, kind, bool(d.get("ok")), ms)
