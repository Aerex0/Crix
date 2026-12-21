"""Pick which tools the LLM sees on each request.

Sending all ~130 tool schemas costs ~10k tokens per request: slow everywhere and
over the per-minute token limit of free tiers like Groq. Instead each request
gets a small core set, the categories the user's words point at, categories used
in the last few turns, and a ``load_tools`` tool to pull in anything else.

Config:
    [agent]
    tools = "auto"          # auto | all
    core_categories = ["basics", "desktop", "shell"]
    sticky_turns = 3        # keep categories used this many turns back
"""

from __future__ import annotations

import re
from typing import Any

from incanta.config import get_config
from incanta.core.context import ToolContext
from incanta.core.tools import REGISTRY, ToolRegistry, tool

DEFAULT_CORE = ["basics", "desktop", "shell"]

# Words that suggest a category. Matched as whole words (prefixes for stems ending in "*").
KEYWORDS: dict[str, list[str]] = {
    "audio": ["volume", "mute", "unmute", "sound", "speaker*", "headphone*", "mic*", "louder", "quieter", "audio", "output", "loud"],
    "media": ["play*", "pause", "resume", "song", "music", "track", "next", "previous", "skip", "spotify", "playing", "podcast", "video"],
    "display": ["bright*", "dim", "night light", "disturb", "dnd", "screen off", "blue light", "monitor"],
    "network": ["wifi", "wi-fi", "internet", "network", "vpn", "ip", "connect*", "ssid", "speed test", "online", "offline", "ethernet"],
    "bluetooth": ["bluetooth", "pair*", "earbud*", "airpod*", "headset"],
    "power": ["battery", "charg*", "suspend", "sleep", "hibernate", "reboot", "restart", "shut*", "power", "awake", "performance mode", "power saver"],
    "packages": ["install*", "uninstall", "update*", "upgrade", "package*", "pacman", "apt", "flatpak", "aur"],
    "processes": ["process*", "kill", "task*", "cpu", "ram", "memory usage", "hogging", "frozen", "not responding"],
    "system": ["slow", "health", "diagnos*", "disk", "storage", "temperature", "hot", "uptime", "system", "fan", "lag*"],
    "files": ["file*", "folder*", "director*", "download*", "document*", "pdf", "photo*", "picture*", "rename", "move", "copy", "delete", "trash", "zip", "unzip", "extract", "archive", "open the", "find"],
    "screen": ["click*", "screen", "button", "see", "look*", "read", "what's this", "what is this", "error", "tab", "menu", "field", "select", "scroll", "screenshot", "page", "window says", "dialog", "check box", "toggle", "element*"],
    "input": ["type", "typing", "press", "key*", "shortcut", "enter", "paste", "mouse", "scroll", "drag", "dictat*", "write"],
    "web": ["search", "google", "look up", "lookup", "web", "website", "browse", "url", "news", "weather", "who is", "what is", "price", "latest", "online"],
    "memory": ["remember", "recall", "forget", "my favorite", "you know", "last time", "prefer*", "note that"],
    "reminders": ["remind*", "timer", "alarm", "in \\d+ minutes", "tell me when", "notify me", "alert me", "countdown", "schedule"],
    "skills": ["skill*", "record*", "macro*", "routine*", "every day", "every morning", "every weekday", "teach", "replay", "workflow",
               "app map*", "saved path*", "app note*"],
    "safety": ["undo", "revert", "take that back", "restore"],
    "apps": ["tab", "tabs", "page", "browser", "link*", "website*", "chrome", "chromium", "brave", "url", "uri"],
    "modes": ["mode", "drive", "guide me", "dry run", "dry-run", "background", "take over", "take the wheel",
              "use my mouse", "show me how", "pretend", "hands off", "my mouse"],
}

_PATTERNS: dict[str, re.Pattern[str]] = {}


def _pattern(category: str) -> re.Pattern[str]:
    if category not in _PATTERNS:
        parts = []
        for w in KEYWORDS.get(category, []):
            if w.endswith("*"):
                parts.append(re.escape(w[:-1]) + r"\w*")
            elif "\\d" in w:
                parts.append(w)
            else:
                parts.append(re.escape(w))
        _PATTERNS[category] = re.compile(r"\b(?:" + "|".join(parts) + r")\b", re.I) if parts else re.compile(r"(?!)")
    return _PATTERNS[category]


def match_categories(text: str, available: set[str]) -> set[str]:
    """Categories whose keywords appear in ``text`` (or whose name does, e.g. MCP servers)."""
    hits = {c for c in KEYWORDS if c in available and _pattern(c).search(text)}
    low = text.lower()
    for c in available - set(KEYWORDS):
        name = c.split(":", 1)[-1].replace("_", " ").lower()
        if name and name in low:
            hits.add(c)
    return hits


class ToolSelector:
    """Tracks which categories are active for one agent session."""

    def __init__(self, registry: ToolRegistry = REGISTRY) -> None:
        cfg = get_config()
        self.registry = registry
        self.mode = str(cfg.get("agent.tools", "auto"))
        self.core = set(cfg.get("agent.core_categories", DEFAULT_CORE))
        self.sticky_turns = int(cfg.get("agent.sticky_turns", 3))
        self._recent: list[set[str]] = []

    def categories(self) -> set[str]:
        return {t.category for t in self.registry.all(llm_only=True)}

    def begin_turn(self, text: str, ctx: ToolContext) -> None:
        available = self.categories()
        picked = (self.core & available) | match_categories(text, available)
        allow = ctx.state.get("skill_tools") or []
        for name in allow:
            spec = self.registry.get(name)
            if spec:
                picked.add(spec.category)
        ctx.state["tool_categories"] = picked
        ctx.state["tool_registry"] = self.registry
        self._recent.append(set())

    def note_used(self, tool_name: str) -> None:
        spec = self.registry.get(tool_name)
        if spec and self._recent:
            self._recent[-1].add(spec.category)

    def active(self, ctx: ToolContext) -> set[str]:
        cats = set(ctx.state.get("tool_categories") or self.core)
        for used in self._recent[-(self.sticky_turns + 1):]:
            cats |= used
        return cats

    def schemas(self, ctx: ToolContext) -> list[dict[str, Any]]:
        if self.mode == "all":
            return [s for s in self.registry.openai_schemas() if s["function"]["name"] != "load_tools"]
        active = self.active(ctx)
        out = [t.openai_schema() for t in self.registry.all(llm_only=True)
               if t.category in active and t.name != "load_tools"]
        rest = sorted(self.categories() - active - {"meta"})
        if rest:
            loader = self.registry.get("load_tools")
            if loader:
                schema = loader.openai_schema()
                schema["function"]["description"] += " Available: " + ", ".join(rest) + "."
                out.append(schema)
        return out


@tool(category="meta", name="load_tools")
def load_tools(ctx: ToolContext, categories: list[str]) -> str:
    """Load more tool categories when none of your current tools fit the task.

    Args:
        categories: Category names from the list below, e.g. ["audio", "files"].
    """
    registry: ToolRegistry = ctx.state.get("tool_registry") or REGISTRY
    known = {t.category for t in registry.all(llm_only=True)}
    wanted = {c.strip().lower() for c in categories}
    good = wanted & known
    bad = wanted - known
    current = set(ctx.state.get("tool_categories") or DEFAULT_CORE)
    ctx.state["tool_categories"] = current | good
    names = sorted(t.name for t in registry.all(llm_only=True) if t.category in good)
    msg = f"Loaded {', '.join(sorted(good))}: {', '.join(names)}." if good else "Nothing loaded."
    if bad:
        msg += f" Unknown: {', '.join(sorted(bad))}. Known: {', '.join(sorted(known - {'meta'}))}."
    return msg
