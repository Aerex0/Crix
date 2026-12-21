"""Desktop adapters + app discovery.

    from incanta.desktop import get_desktop, find_apps
    d = get_desktop()            # cached; HyprlandAdapter, SwayAdapter, GnomeAdapter, ...
    d.list_windows()

Detection order: config ``desktop.adapter`` (hyprland|sway|gnome|kde|x11|generic),
then the environment (HYPRLAND_INSTANCE_SIGNATURE, SWAYSOCK, XDG_CURRENT_DESKTOP,
KDE_FULL_SESSION, XDG_SESSION_TYPE). Falls back to ``GenericAdapter``.

App discovery (``find_apps``/``list_desktop_entries``) reads XDG ``.desktop``
files (user dir, XDG_DATA_DIRS, flatpak and snap exports).
"""

from __future__ import annotations

import configparser
import logging
import os
import re
import shlex
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from incanta.desktop.base import DesktopAdapter, Monitor, NotSupported, Window

log = logging.getLogger("incanta.desktop")

_ADAPTERS = {
    "hyprland": ("incanta.desktop.hyprland", "HyprlandAdapter"),
    "sway": ("incanta.desktop.sway", "SwayAdapter"),
    "gnome": ("incanta.desktop.gnome", "GnomeAdapter"),
    "kde": ("incanta.desktop.kde", "KdeAdapter"),
    "x11": ("incanta.desktop.x11", "X11Adapter"),
    "generic": ("incanta.desktop.generic", "GenericAdapter"),
}
DETECT_ORDER = ["hyprland", "sway", "gnome", "kde", "x11"]


def _load(name: str) -> type[DesktopAdapter]:
    import importlib

    mod, cls = _ADAPTERS[name]
    return getattr(importlib.import_module(mod), cls)


def detect_adapter_name() -> str:
    try:
        from incanta.config import get_config

        forced = str(get_config().get("desktop.adapter", "auto") or "auto").lower()
    except Exception:  # noqa: BLE001
        forced = "auto"
    if forced != "auto":
        if forced not in _ADAPTERS:
            raise ValueError(f"desktop.adapter must be one of {sorted(_ADAPTERS)} or 'auto', not {forced!r}")
        return forced
    for name in DETECT_ORDER:
        try:
            if _load(name).detect():
                return name
        except Exception as e:  # noqa: BLE001
            log.debug("detect %s failed: %s", name, e)
    return "generic"


@lru_cache(maxsize=1)
def get_desktop() -> DesktopAdapter:
    name = detect_adapter_name()
    adapter = _load(name)()
    log.info("desktop adapter: %s", name)
    return adapter


def reset_desktop() -> None:
    """For tests / after config changes."""
    get_desktop.cache_clear()


# ---------------------------------------------------------------------------
# .desktop app discovery
# ---------------------------------------------------------------------------

_FIELD_CODES = re.compile(r"%[fFuUdDnNickvm]")


@dataclass
class DesktopEntry:
    id: str                      # "org.mozilla.firefox" (file name without .desktop)
    name: str
    path: str
    exec: str = ""
    generic_name: str = ""
    keywords: list[str] = field(default_factory=list)
    categories: list[str] = field(default_factory=list)
    wm_class: str = ""
    terminal: bool = False
    no_display: bool = False
    icon: str = ""

    def command(self) -> list[str]:
        """Exec line with field codes stripped, ready for Popen."""
        cmd = _FIELD_CODES.sub("", self.exec).replace("%%", "%")
        try:
            argv = [a for a in shlex.split(cmd) if a]
        except ValueError:
            argv = cmd.split()
        return argv

    def binary(self) -> str:
        argv = self.command()
        # Skip "env FOO=bar" and flatpak wrappers to get a meaningful program name.
        while argv and (argv[0] == "env" or "=" in argv[0]):
            argv = argv[1:]
        if argv and Path(argv[0]).name == "flatpak" and "run" in argv:
            rest = [a for a in argv[argv.index("run") + 1 :] if not a.startswith("-")]
            return rest[0].split(".")[-1].lower() if rest else "flatpak"
        return Path(argv[0]).name.lower() if argv else ""


def application_dirs() -> list[Path]:
    home = Path.home()
    data_home = Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
    dirs = [data_home / "applications"]
    for d in (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":"):
        if d:
            dirs.append(Path(d) / "applications")
    dirs += [
        data_home / "flatpak/exports/share/applications",
        Path("/var/lib/flatpak/exports/share/applications"),
        Path("/var/lib/snapd/desktop/applications"),
    ]
    seen, out = set(), []
    for d in dirs:
        key = str(d.resolve()) if d.exists() else str(d)
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def parse_desktop_file(path: Path, desktop_id: str) -> DesktopEntry | None:
    cp = configparser.RawConfigParser(strict=False, interpolation=None)
    cp.optionxform = str  # type: ignore[assignment]
    try:
        cp.read(path, encoding="utf-8")
    except (configparser.Error, UnicodeDecodeError, OSError):
        return None
    if not cp.has_section("Desktop Entry"):
        return None
    s = cp["Desktop Entry"]
    if s.get("Type", "Application") != "Application":
        return None
    if s.get("Hidden", "false").lower() == "true":
        return DesktopEntry(id=desktop_id, name="", path=str(path), no_display=True, exec="")  # masks lower dirs

    def lst(key: str) -> list[str]:
        return [k.strip() for k in s.get(key, "").split(";") if k.strip()]

    return DesktopEntry(
        id=desktop_id,
        name=s.get("Name", desktop_id),
        path=str(path),
        exec=s.get("Exec", ""),
        generic_name=s.get("GenericName", ""),
        keywords=lst("Keywords"),
        categories=lst("Categories"),
        wm_class=s.get("StartupWMClass", ""),
        terminal=s.get("Terminal", "false").lower() == "true",
        no_display=s.get("NoDisplay", "false").lower() == "true",
        icon=s.get("Icon", ""),
    )


def list_desktop_entries(dirs: list[Path] | None = None, include_hidden: bool = False) -> list[DesktopEntry]:
    """All applications, earlier dirs overriding later ones (XDG rules)."""
    found: dict[str, DesktopEntry | None] = {}
    for base in dirs if dirs is not None else application_dirs():
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*.desktop")):
            did = str(p.relative_to(base))[: -len(".desktop")].replace("/", "-")
            if did in found:
                continue
            found[did] = parse_desktop_file(p, did)
    out = [e for e in found.values() if e and e.exec]
    if not include_hidden:
        out = [e for e in out if not e.no_display]
    return sorted(out, key=lambda e: e.name.lower())


def find_apps(query: str, entries: list[DesktopEntry] | None = None, limit: int = 5) -> list[tuple[float, DesktopEntry]]:
    """Fuzzy-match an app by Name, GenericName, Keywords, Exec and id. Best first."""
    from rapidfuzz import fuzz

    q = query.lower().strip()
    if not q:
        return []
    pool = entries if entries is not None else list_desktop_entries(include_hidden=True)
    scored: list[tuple[float, DesktopEntry]] = []
    for e in pool:
        name = e.name.lower()
        bin_ = e.binary()
        short_id = e.id.lower().split(".")[-1]
        if q in (name, e.id.lower(), short_id):
            s = 200.0
        elif q == bin_:
            # Several launchers can run one binary (thunar and its Bulk Rename tool):
            # the one named after it must win.
            s = 190.0
        else:
            s = max(
                fuzz.WRatio(q, name) + (25 if name.startswith(q) else 0),
                fuzz.ratio(q, bin_) + (20 if bin_.startswith(q) else 0),
                fuzz.ratio(q, short_id),
                fuzz.WRatio(q, e.generic_name.lower()) * 0.85 if e.generic_name else 0,
                max((fuzz.ratio(q, k.lower()) for k in e.keywords), default=0) * 0.8,
            )
        if e.no_display:
            s -= 30
        if s >= 70:
            scored.append((s, e))
    scored.sort(key=lambda t: (-t[0], len(t[1].name)))
    return scored[:limit]


def terminal_command() -> list[str]:
    """Best guess at the user's terminal, for Terminal=true apps."""
    import shutil

    try:
        from incanta.config import get_config

        cfg = get_config().get("desktop.terminal")
    except Exception:  # noqa: BLE001
        cfg = None
    for cand in [cfg, os.environ.get("TERMINAL"), "foot", "kitty", "alacritty", "wezterm", "ghostty",
                 "gnome-terminal", "konsole", "xfce4-terminal", "xterm"]:
        if cand and shutil.which(shlex.split(cand)[0]):
            argv = shlex.split(cand)
            sep = {"gnome-terminal": "--", "wezterm": "start", "konsole": "-e", "xfce4-terminal": "-x", "xterm": "-e", "alacritty": "-e", "ghostty": "-e"}
            extra = sep.get(Path(argv[0]).name)
            return argv + ([extra] if extra else [])
    return ["xterm", "-e"]


__all__ = [
    "DesktopAdapter",
    "DesktopEntry",
    "Monitor",
    "NotSupported",
    "Window",
    "application_dirs",
    "find_apps",
    "get_desktop",
    "list_desktop_entries",
    "reset_desktop",
    "terminal_command",
]
