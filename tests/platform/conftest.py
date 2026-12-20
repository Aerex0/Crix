"""Isolate every platform test from the user's real config, data and desktop."""

from __future__ import annotations

import pytest

from crix.config import reset_config


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    env = {
        "CRIX__PATHS__DATA_DIR": str(tmp_path / "data"),
        "CRIX__PATHS__CACHE_DIR": str(tmp_path / "cache"),
        "CRIX__PATHS__STATE_DIR": str(tmp_path / "state"),
        "CRIX__SKILLS__DIR": str(tmp_path / "skills"),
        "CRIX__WATCHERS__DESKTOP_NOTIFY": "false",
        "CRIX__WATCHERS__NOTIFICATIONS__ENABLED": "false",
        "CRIX__MEMORY__MIGRATE_LEGACY": "false",
        "CRIX_CONFIG": str(tmp_path / "none.toml"),
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    reset_config()
    from crix import memory

    memory.get_store.cache_clear()
    import crix.skills.loader as loader

    loader._LIB = None
    yield tmp_path
    reset_config()
    memory.get_store.cache_clear()
    loader._LIB = None


@pytest.fixture
def ctx():
    from crix.core.context import ToolContext

    async def yes(prompt, risk):
        c.asked.append(prompt)
        return True

    c = ToolContext(confirm_fn=yes, origin="test", mode="normal")
    c.asked = []  # type: ignore[attr-defined]
    return c
