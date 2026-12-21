"""Check a ``done`` summary against what is on screen before believing it.

A model that claims "opened Documents/projects" is judged by the window title
and the element names it will see next. Only path-like claims are checked:
they are the ones models invent, or copy from somewhere that is not the screen
(a terminal's working directory).
"""

from __future__ import annotations

import os
import re
from typing import Any

_PATH = re.compile(r"(?<![\w])(?:~|\.\.?)?/[\w.~\-/]*[\w~\-]")


def path_claims(summary: str) -> list[str]:
    """Last segment of every path-like token in ``summary`` ("~/Documents/projects" -> "projects")."""
    out: list[str] = []
    for token in _PATH.findall(summary):
        segment = token.rstrip("/").rsplit("/", 1)[-1]
        if segment and segment not in ("~", ".", "..") and segment not in out:
            out.append(segment)
    return out


def strip_cwd(summary: str, cwd: str | None = None) -> str:
    """Drop the process working directory (and its ``~`` form) from ``summary``: it is never on screen."""
    cwd = cwd or os.getcwd()
    home = os.path.expanduser("~")
    forms = [cwd] + ([f"~{cwd[len(home):]}"] if cwd.startswith(home + "/") else [])
    for form in forms:
        summary = summary.replace(form, "").replace("  ", " ")
    return summary.strip()


def contradiction(summary: str, window_title: str, element_names: list[str]) -> str | None:
    """A short note for the model when a path in ``summary`` shows on neither the title nor the elements."""
    claims = path_claims(summary)
    if not claims:
        return None
    haystack = " ".join([window_title, *element_names]).lower()
    missing = [c for c in claims if c.lower() not in haystack]
    if not missing:
        return None
    return f'"{missing[0]}" is not on screen; the window title is "{window_title}". Check, then finish.'


def table_names(table: Any) -> list[str]:
    return [str(getattr(e, "name", "") or "") for e in getattr(table, "elements", []) or []]
