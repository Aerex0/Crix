"""Decide whether a request is about a window that is already open.

"In Thunar, open documents" means: look at the Thunar window and act in it.
Launching, xdg-open or the no-LLM fast path would open a second window, so
when the request names an open app (or an in-app action targets the focused,
non-terminal app) the agent offers screen mode and a hint instead.

Cheap by design: one window-list lookup (the caller caches it for the turn)
and a few regexes. No model call.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable

from incanta.system.files import is_file_manager

TERMINAL_IDS = frozenset({
    "foot", "footclient", "alacritty", "kitty", "wezterm", "org.wezfurlong.wezterm", "ghostty", "konsole",
    "xterm", "urxvt", "st", "gnome-terminal", "gnome-terminal-server", "org.gnome.terminal", "xfce4-terminal",
    "terminator", "tilix", "ptyxis", "org.gnome.ptyxis", "com.mitchellh.ghostty",
})
BROWSER_WORDS = ("firefox", "chrome", "chromium", "brave", "vivaldi", "zen", "librewolf", "epiphany", "opera", "edge")

# Generic phrases that name a kind of app rather than one program.
_KIND_WORDS = {
    "file manager": "file_manager", "files": "file_manager", "file browser": "file_manager",
    "browser": "browser", "web browser": "browser",
}
_NAMED = re.compile(r"\b(?:in|on|inside|within|from|using)\s+(?:the\s+)?(?P<app>[a-z][a-z0-9+.\-]*(?:\s(?:manager|browser))?)", re.I)
# Actions that only make sense inside the app the user is looking at.
_IN_APP = re.compile(
    r"^\s*(?:(?:please|now|then|and)\s+)*(?:open|go\s+(?:back|forward|up|into|to)|select|close\s+this|enter|"
    r"navigate|scroll|switch\s+(?:to\s+)?(?:the\s+)?(?:next|previous)|next\s+tab|previous\s+tab|back|forward)\b",
    re.I,
)
_LAUNCH_ONLY = re.compile(r"^\s*(?:please\s+)?(?:launch|start|run|fire up)\b", re.I)

HINT = (
    "The user named an app that is already open ({app}). Act inside that window by looking at the screen "
    "(use_screen, the element tools). Do not launch the app and do not use open_file, open_app or xdg-open "
    "for things inside it: they open new windows."
)


@dataclass(frozen=True)
class AppScope:
    app_id: str
    title: str
    why: str            # "named" or "focused"

    @property
    def is_file_manager(self) -> bool:
        return is_file_manager(self.app_id)

    @property
    def is_browser(self) -> bool:
        return any(b in self.app_id.lower() for b in BROWSER_WORDS)

    def hint(self) -> str:
        return HINT.format(app=self.app_id)


def _short(app_id: str) -> str:
    return app_id.lower().rsplit(".", 1)[-1]


def _is_terminal(app_id: str) -> bool:
    low = app_id.lower()
    return low in TERMINAL_IDS or _short(low) in TERMINAL_IDS


def _matches(word: str, window: Any) -> bool:
    kind = _KIND_WORDS.get(word)
    if kind == "file_manager":
        return is_file_manager(window.app_id)
    if kind == "browser":
        return any(b in window.app_id.lower() for b in BROWSER_WORDS)
    low = window.app_id.lower()
    return word in (low, _short(low)) or (len(word) >= 3 and low.startswith(word))


def find_scope(text: str, windows: list[Any], resolve_name: Callable[[str], str | None] | None = None) -> AppScope | None:
    """The open, non-terminal window the request is about, or None.

    ``resolve_name`` maps a spoken app name to a window class through the desktop
    entries ("files" -> "thunar"); only asked when no window matched directly.
    """
    if _LAUNCH_ONLY.search(text):
        return None
    pool = [w for w in windows if w.app_id and not _is_terminal(w.app_id)]
    for m in _NAMED.finditer(text):
        word = m.group("app").lower()
        word = " ".join(word.split())
        hits = [w for w in pool if _matches(word, w)]
        if not hits and resolve_name is not None:
            resolved = resolve_name(word)
            hits = [w for w in pool if resolved and _matches(resolved.lower(), w)]
        if hits:
            best = next((w for w in hits if w.focused), hits[0])
            return AppScope(best.app_id, best.title, "named")
    focused = next((w for w in windows if w.focused), None)
    if focused is None or not focused.app_id or _is_terminal(focused.app_id):
        return None
    if _IN_APP.search(text):
        return AppScope(focused.app_id, focused.title, "focused")
    return None


def skips_fast_path(scope: AppScope | None, text: str, is_installed_app: Any = None) -> bool:
    """True when the no-LLM router must not take this request.

    Named windows always skip it. A merely focused app skips it for file
    managers and browsers (where "open X" means an item in the window), unless
    the thing after "open" is itself an installed app ("open firefox").
    """
    if scope is None:
        return False
    if scope.why == "named":
        return True
    if not (scope.is_file_manager or scope.is_browser):
        return False
    m = re.match(r"\s*(?:please\s+)?open\s+(?:the\s+)?(?P<x>.+?)\s*$", text, re.I)
    if m and is_installed_app is not None and is_installed_app(m.group("x")):
        return False
    return True


def desktop_entry_app_id(name: str) -> str | None:
    """Window class for a spoken app name via the desktop entries, or None when not a clear match."""
    from incanta.desktop import find_apps

    hits = find_apps(name, limit=1)
    if not hits or hits[0][0] < 150:
        return None
    return hits[0][1].id.lower().removesuffix(".desktop")


def is_installed_app(name: str) -> bool:
    return desktop_entry_app_id(name) is not None
