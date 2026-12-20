"""Shared helpers for the system backends.

Every backend runs external programs through :func:`run` and looks them up
with :func:`which` (always as ``_util.run`` / ``_util.which``) so tests can
patch one place.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence, TypeVar

T = TypeVar("T")


class CommandError(RuntimeError):
    """An external command failed or is missing. The message is user-facing."""


@dataclass
class Proc:
    rc: int
    out: str
    err: str = ""

    @property
    def ok(self) -> bool:
        return self.rc == 0


def which(name: str) -> str | None:
    return shutil.which(name)


def host_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """The environment without Incanta's virtualenv, so system Python tools
    (powerprofilesctl, ...) use the system interpreter."""
    import sys

    env = dict(os.environ if base is None else base)
    venv = env.pop("VIRTUAL_ENV", None) or (sys.prefix if sys.prefix != sys.base_prefix else None)
    env.pop("PYTHONHOME", None)
    env.pop("PYTHONPATH", None)
    env.pop("UV_RUN_RECURSION_DEPTH", None)
    if venv:
        vbin = os.path.join(venv, "bin")
        env["PATH"] = ":".join(p for p in env.get("PATH", "").split(":") if p and os.path.normpath(p) != vbin)
    return env


def run(argv: Sequence[str], timeout: float = 10, input: str | None = None,
        env: dict[str, str] | None = None) -> Proc:
    """Run a program (no shell). Never raises for a non-zero exit."""
    env = host_env(env)
    try:
        cp = subprocess.run(
            list(argv), capture_output=True, text=True, timeout=timeout, input=input,
            stdin=None if input is not None else subprocess.DEVNULL,
            env=env, errors="replace",
        )
        return Proc(cp.returncode, cp.stdout or "", cp.stderr or "")
    except FileNotFoundError:
        return Proc(127, "", f"{argv[0]}: not found")
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return Proc(124, out, f"{argv[0]} timed out after {timeout:g}s")


def check(argv: Sequence[str], timeout: float = 10, **kw: Any) -> str:
    """Run and return stdout, raising CommandError with stderr on failure."""
    p = run(argv, timeout=timeout, **kw)
    if not p.ok:
        msg = (p.err or p.out).strip().splitlines()
        raise CommandError(f"{argv[0]} failed: {msg[-1] if msg else 'exit ' + str(p.rc)}")
    return p.out


def spawn(argv: Sequence[str], env: dict[str, str] | None = None) -> int:
    """Start a detached background program. Returns its pid."""
    proc = subprocess.Popen(
        list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True, env=host_env(env),
    )
    return proc.pid


def need(*names: str) -> str:
    """Return the first available program or raise a friendly CommandError."""
    for n in names:
        if which(n):
            return n
    raise CommandError(f"I need {' or '.join(names)} for that, and it isn't installed.")


# ---------------------------------------------------------------------------
# Fuzzy matching
# ---------------------------------------------------------------------------

def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def score(query: str, candidate: str) -> float:
    """0..100 similarity, tolerant of word order, partial words and punctuation."""
    q, c = _norm(query), _norm(candidate)
    if not q or not c:
        return 0.0
    if q == c:
        return 100.0
    try:
        from rapidfuzz import fuzz

        s = max(fuzz.WRatio(q, c), fuzz.token_set_ratio(q, c))
    except ImportError:  # pragma: no cover
        import difflib

        s = difflib.SequenceMatcher(None, q, c).ratio() * 100
    if q in c:
        s = max(s, 90.0 if c.startswith(q) else 85.0)
    return float(s)


def best_match(query: str, items: Iterable[T], key: Callable[[T], str] = str,
               cutoff: float = 60.0) -> T | None:
    ranked = rank(query, items, key, cutoff)
    return ranked[0] if ranked else None


def rank(query: str, items: Iterable[T], key: Callable[[T], str] = str,
         cutoff: float = 60.0) -> list[T]:
    scored = [(score(query, key(it)), i, it) for i, it in enumerate(items)]
    scored = [s for s in scored if s[0] >= cutoff]
    scored.sort(key=lambda s: (-s[0], s[1]))
    return [s[2] for s in scored]


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

_XDG_NAMES = {
    "downloads": "DOWNLOAD", "download": "DOWNLOAD", "desktop": "DESKTOP",
    "documents": "DOCUMENTS", "docs": "DOCUMENTS", "music": "MUSIC",
    "pictures": "PICTURES", "photos": "PICTURES", "images": "PICTURES",
    "videos": "VIDEOS", "movies": "VIDEOS", "templates": "TEMPLATES", "public": "PUBLICSHARE",
}


def xdg_user_dir(kind: str) -> Path | None:
    key = _XDG_NAMES.get(kind.lower().strip())
    if not key:
        return None
    home = Path.home()
    cfg = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "user-dirs.dirs"
    try:
        for line in cfg.read_text().splitlines():
            m = re.match(rf'XDG_{key}_DIR="(.*)"', line.strip())
            if m:
                return Path(m.group(1).replace("$HOME", str(home)))
    except OSError:
        pass
    default = {"DOWNLOAD": "Downloads", "PUBLICSHARE": "Public"}.get(key, key.title())
    return home / default


def user_path(p: str | os.PathLike[str], base: Path | None = None) -> Path:
    """Expand ``~``, ``$VARS`` and spoken folder names ("downloads/x.pdf")."""
    s = os.path.expandvars(os.path.expanduser(str(p).strip()))
    path = Path(s)
    if not path.is_absolute():
        first, _, rest = s.partition("/")
        root = Path(base or Path.home())
        xdg = xdg_user_dir(first) if first.lower() in _XDG_NAMES else None
        if xdg is not None and not (root / first).exists():
            path = xdg / rest if rest else xdg
        else:
            path = root / s
    return Path(os.path.normpath(path))


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def human_duration(seconds: float) -> str:
    seconds = int(seconds)
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, _ = divmod(rem, 60)
    parts = []
    if d:
        parts.append(f"{d} day{'s' * (d != 1)}")
    if h:
        parts.append(f"{h} hour{'s' * (h != 1)}")
    if m and not d:
        parts.append(f"{m} minute{'s' * (m != 1)}")
    return " ".join(parts) or "less than a minute"


def cfg(key: str, default: Any = None) -> Any:
    try:
        from incanta.config import get_config

        return get_config().get(key, default)
    except Exception:  # noqa: BLE001
        return default
