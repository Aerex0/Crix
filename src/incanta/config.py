"""Configuration for Incanta.

Sources, later ones win:
  1. built-in defaults (each subsystem passes its own default to ``cfg.get``)
  2. ``~/.config/incanta/config.toml``  (or $INCANTA_CONFIG)
  3. ``.env`` in the working dir and ``~/.config/incanta/.env`` (API keys live here)
  4. environment variables ``INCANTA__SECTION__KEY=value`` (double underscore = dot)

Subsystems own their keys. Read them with a dotted path and a default:

    from incanta.config import get_config
    engine = get_config().get("voice.stt.engine", "faster-whisper")

Every key a module reads must be documented in ``config.example.toml``.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None  # type: ignore


def _xdg(var: str, fallback: str) -> Path:
    return Path(os.environ.get(var) or Path.home() / fallback)


def config_dir() -> Path:
    return _xdg("XDG_CONFIG_HOME", ".config") / "incanta"


def _data_dir() -> Path:
    return _xdg("XDG_DATA_HOME", ".local/share") / "incanta"


def _cache_dir() -> Path:
    return _xdg("XDG_CACHE_HOME", ".cache") / "incanta"


def _state_dir() -> Path:
    return _xdg("XDG_STATE_HOME", ".local/state") / "incanta"


def migrate_legacy_dirs() -> list[tuple[Path, Path]]:
    """Move data from the project's old name (Crix) to the new one, once.

    Each old XDG folder (``~/.config/crix`` and friends) is renamed to its
    ``incanta`` counterpart when the new one does not exist yet, so API keys,
    downloaded models, memory and the audit log carry over. Returns the moves.
    """
    moved = []
    for var, fallback in (("XDG_CONFIG_HOME", ".config"), ("XDG_DATA_HOME", ".local/share"),
                          ("XDG_CACHE_HOME", ".cache"), ("XDG_STATE_HOME", ".local/state")):
        old, new = _xdg(var, fallback) / "crix", _xdg(var, fallback) / "incanta"
        if old.is_dir() and not new.exists():
            try:
                old.rename(new)
                moved.append((old, new))
            except OSError:
                pass
    return moved


# Import-time snapshots, kept for callers that only need a default path.
CONFIG_DIR = config_dir()
DATA_DIR = _data_dir()
CACHE_DIR = _cache_dir()
STATE_DIR = _state_dir()


def _coerce(value: str) -> Any:
    low = value.strip().lower()
    if low in {"true", "yes", "on"}:
        return True
    if low in {"false", "no", "off"}:
        return False
    for cast in (int, float):
        try:
            return cast(value)
        except ValueError:
            pass
    return value


def _set_dotted(data: dict, dotted: str, value: Any) -> None:
    parts = dotted.split(".")
    node = data
    for part in parts[:-1]:
        node = node.setdefault(part, {})
    node[parts[-1]] = value


@dataclass
class Config:
    data: dict[str, Any] = field(default_factory=dict)
    path: Path | None = None

    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def section(self, dotted: str) -> dict[str, Any]:
        value = self.get(dotted, {})
        return value if isinstance(value, dict) else {}

    def set(self, dotted: str, value: Any) -> None:
        """Set a value in memory (e.g. from CLI flags). Not persisted."""
        _set_dotted(self.data, dotted, value)

    # Well-known paths -------------------------------------------------
    @property
    def config_dir(self) -> Path:
        return config_dir()

    @property
    def data_dir(self) -> Path:
        p = Path(self.get("paths.data_dir", _data_dir())).expanduser()
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def cache_dir(self) -> Path:
        p = Path(self.get("paths.cache_dir", _cache_dir())).expanduser()
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def state_dir(self) -> Path:
        p = Path(self.get("paths.state_dir", _state_dir())).expanduser()
        p.mkdir(parents=True, exist_ok=True)
        return p


def load_config(path: str | Path | None = None) -> Config:
    migrate_legacy_dirs()
    if load_dotenv is not None and not os.environ.get("INCANTA_NO_DOTENV"):
        load_dotenv(config_dir() / ".env", override=False)
        load_dotenv(Path.cwd() / ".env", override=False)

    cfg_path = Path(path or os.environ.get("INCANTA_CONFIG") or config_dir() / "config.toml").expanduser()
    data: dict[str, Any] = {}
    if cfg_path.exists():
        with cfg_path.open("rb") as fh:
            data = tomllib.load(fh)

    for key, value in os.environ.items():
        if key.startswith("INCANTA__"):
            dotted = key[len("INCANTA__"):].lower().replace("__", ".")
            _set_dotted(data, dotted, _coerce(value))

    return Config(data=data, path=cfg_path if cfg_path.exists() else None)


@lru_cache(maxsize=1)
def get_config() -> Config:
    return load_config()


def reset_config() -> None:
    """For tests: drop the cached config."""
    get_config.cache_clear()
