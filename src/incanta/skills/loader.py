"""Skills: Markdown playbooks the agent can follow.

A skill is a ``.md`` file with YAML frontmatter::

    ---
    name: focus-mode
    description: Silence distractions and start a deep-work session.
    triggers: ["focus mode", "i need to focus", "deep work"]
    tools: [do_not_disturb, list_windows, close_window, media_control]   # optional allowlist
    args:
      minutes: {description: "Session length", default: 50}
    ---
    1. Turn on do-not-disturb with do_not_disturb(on=true).
    2. ... use {{minutes}} for arguments ...

Search path (later wins on name clash): bundled ``examples/skills``, every
``skills.dirs`` entry, then ``~/.config/incanta/skills`` (``skills.dir``).

``run_skill(name, args)`` returns the body as a plan; the agent loop simply
treats that tool output as instructions and executes the steps with its tools.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from incanta.config import get_config

log = logging.getLogger("incanta.skills")

_FRONT = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.S)
_VAR = re.compile(r"\{\{\s*([a-zA-Z_][\w]*)\s*\}\}")


@dataclass
class Skill:
    name: str
    description: str
    body: str
    triggers: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    args: dict[str, dict[str, Any]] = field(default_factory=dict)
    path: Path | None = None
    bundled: bool = False

    def render(self, args: dict[str, Any] | None = None) -> str:
        values = {k: (v or {}).get("default", "") for k, v in self.args.items()}
        values.update({k: v for k, v in (args or {}).items() if v not in (None, "")})
        missing = [k for k, spec in self.args.items() if (spec or {}).get("required") and not values.get(k)]
        if missing:
            raise ValueError(f"Skill '{self.name}' needs: {', '.join(missing)}")
        return _VAR.sub(lambda m: str(values.get(m.group(1), m.group(0))), self.body).strip()


def parse_skill(text: str, path: Path | None = None, bundled: bool = False) -> Skill:
    m = _FRONT.match(text.lstrip("\ufeff"))
    if not m:
        raise ValueError("missing YAML frontmatter (--- ... ---)")
    meta = yaml.safe_load(m.group(1)) or {}
    if not isinstance(meta, dict):
        raise ValueError("frontmatter must be a mapping")
    name = str(meta.get("name") or (path.stem if path else "")).strip()
    if not name:
        raise ValueError("skill has no name")
    triggers = meta.get("triggers") or []
    if isinstance(triggers, str):
        triggers = [triggers]
    tools = meta.get("tools") or []
    if isinstance(tools, str):
        tools = [t.strip() for t in tools.split(",") if t.strip()]
    args = meta.get("args") or {}
    if isinstance(args, list):
        args = {str(a): {} for a in args}
    args = {str(k): (v if isinstance(v, dict) else {"description": str(v)}) for k, v in args.items()}
    return Skill(
        name=name,
        description=str(meta.get("description", "")).strip(),
        body=m.group(2).strip(),
        triggers=[str(t).lower().strip() for t in triggers if str(t).strip()],
        tools=[str(t) for t in tools],
        args=args,
        path=path,
        bundled=bundled,
    )


def user_dir() -> Path:
    cfg = get_config()
    return Path(cfg.get("skills.dir", cfg.config_dir / "skills")).expanduser()


def bundled_dir() -> Path | None:
    here = Path(__file__).resolve()
    for parent in here.parents:
        cand = parent / "examples" / "skills"
        if cand.is_dir():
            return cand
    return None


def search_dirs() -> list[tuple[Path, bool]]:
    cfg = get_config()
    dirs: list[tuple[Path, bool]] = []
    b = bundled_dir()
    if b and cfg.get("skills.include_examples", True):
        dirs.append((b, True))
    for d in cfg.get("skills.dirs", []) or []:
        dirs.append((Path(d).expanduser(), False))
    dirs.append((user_dir(), False))
    return dirs


class SkillLibrary:
    def __init__(self, dirs: list[tuple[Path, bool]] | None = None) -> None:
        self.dirs = dirs
        self.skills: dict[str, Skill] = {}
        self.errors: dict[str, str] = {}
        self.reload()

    def reload(self) -> None:
        self.skills.clear()
        self.errors.clear()
        disabled = set(get_config().get("skills.disabled", []) or [])
        for d, bundled in self.dirs if self.dirs is not None else search_dirs():
            if not d.is_dir():
                continue
            for f in sorted(d.glob("*.md")):
                if f.name.lower() == "readme.md":
                    continue
                try:
                    s = parse_skill(f.read_text(encoding="utf-8"), f, bundled)
                except Exception as e:  # noqa: BLE001
                    self.errors[str(f)] = str(e)
                    log.warning("skill %s invalid: %s", f, e)
                    continue
                if s.name not in disabled:
                    self.skills[s.name] = s

    def get(self, name: str) -> Skill | None:
        key = name.strip().lower().replace(" ", "-")
        if key in self.skills:
            return self.skills[key]
        for s in self.skills.values():
            if s.name.lower() == name.strip().lower():
                return s
        from rapidfuzz import process

        best = process.extractOne(key, list(self.skills), score_cutoff=80)
        return self.skills[best[0]] if best else None

    def match(self, text: str) -> Skill | None:
        """Deterministic trigger match on an utterance (for the fast router)."""
        t = " " + re.sub(r"[^\w\s']", " ", text.lower()) + " "
        t = re.sub(r"\s+", " ", t)
        best: tuple[int, Skill] | None = None
        for s in self.skills.values():
            for trig in s.triggers:
                if f" {trig} " in t and (best is None or len(trig) > best[0]):
                    best = (len(trig), s)
        return best[1] if best else None

    def prompt_snippet(self, max_items: int = 40) -> str:
        if not self.skills:
            return ""
        lines = ["Skills (playbooks). When a request matches one, call run_skill(name) and follow the plan it returns:"]
        for s in list(self.skills.values())[:max_items]:
            say = f" (e.g. \"{s.triggers[0]}\")" if s.triggers else ""
            lines.append(f"- {s.name}: {s.description}{say}")
        return "\n".join(lines)

    def instructions(self, name: str, args: dict[str, Any] | None = None) -> str:
        s = self.get(name)
        if s is None:
            raise LookupError(f"No skill named '{name}'. Available: {', '.join(sorted(self.skills)) or 'none'}.")
        body = s.render(args)
        head = [f"SKILL '{s.name}' loaded. Execute this plan now, step by step, using your tools.",
                "Skip steps that clearly don't apply, keep spoken replies short, and report the outcome in one or two sentences."]
        if s.tools:
            head.append(f"Use only these tools for this skill: {', '.join(s.tools)}.")
        if args:
            head.append("Arguments: " + ", ".join(f"{k}={v}" for k, v in args.items()))
        return "\n".join(head) + "\n\n" + body


_LIB: SkillLibrary | None = None


def get_library(reload: bool = False) -> SkillLibrary:
    global _LIB
    if _LIB is None:
        _LIB = SkillLibrary()
    elif reload:
        _LIB.reload()
    return _LIB


def prompt_snippet() -> str:
    try:
        return get_library().prompt_snippet()
    except Exception:  # noqa: BLE001
        log.warning("skills unavailable", exc_info=True)
        return ""


TEMPLATE = """---
name: {name}
description: One line - what this does and when to use it.
triggers: ["{phrase}"]
# tools: [open_app, focus_window]     # optional allowlist
# args:
#   topic: {{description: "What to look up", default: "linux news"}}
---
1. First step, naming the tool to use (e.g. open_app("firefox")).
2. Next step.
3. Say a one-sentence summary when done.
"""
