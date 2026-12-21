"""Tool modules. Importing a module registers its tools in ``incanta.core.tools.REGISTRY``.

Each module groups one area. ``load_all()`` imports them all and skips any
that fail (missing optional dependency, wrong desktop, ...), so one broken
area never takes Incanta down.
"""

from __future__ import annotations

import importlib
import logging

log = logging.getLogger("incanta.tools")

# Order matters only for logging. Each entry: module under incanta.tools.
TOOL_MODULES = [
    "basics",        # time, notes, misc           (brain)
    "desktop",       # windows, workspaces, apps   (desktop)
    "input",         # keyboard, mouse             (desktop)
    "screen",        # screenshots, a11y tree, vision clicking (perception)
    "elements",      # numbered element table: press/type/focus by number (perception)
    "system",        # audio, media, network, bluetooth, power, display, packages, processes
    "files",         # find/open/move/trash files  (system)
    "shell",         # guarded shell               (safety)
    "web",           # search, open url, browser agent (platform)
    "apps",          # browser DevTools, URL schemes, D-Bus app inventory
    "memory",        # long-term memory            (platform)
    "skills",        # skills, macros, routines    (platform)
    "reminders",     # timers, reminders, watchers (platform)
    "appmaps",       # learned UI paths, per-app notes (platform)
    "incanta.integrations.mcp_client",  # tools proxied from configured MCP servers
    "incanta.core.modes",  # set_act_mode + "guide me" / "drive mode" fast path
]

_loaded = False
FAILED: dict[str, str] = {}


def load_all(extra: list[str] | None = None) -> None:
    global _loaded
    if _loaded and not extra:
        return
    for mod in TOOL_MODULES + list(extra or []):
        name = mod if "." in mod else f"incanta.tools.{mod}"
        try:
            importlib.import_module(name)
        except ModuleNotFoundError as e:
            if e.name == name:
                continue  # module not written yet
            FAILED[mod] = f"{type(e).__name__}: {e}"
            log.warning("tool module %s unavailable: %s", mod, e)
        except Exception as e:  # noqa: BLE001
            FAILED[mod] = f"{type(e).__name__}: {e}"
            log.warning("tool module %s failed to load: %s", mod, e)
    _loaded = True
