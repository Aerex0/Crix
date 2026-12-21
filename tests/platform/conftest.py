"""Isolate every platform test from the user's real config, data and desktop."""

from __future__ import annotations

import pytest

from incanta.config import reset_config


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    env = {
        "INCANTA__PATHS__DATA_DIR": str(tmp_path / "data"),
        "INCANTA__PATHS__CACHE_DIR": str(tmp_path / "cache"),
        "INCANTA__PATHS__STATE_DIR": str(tmp_path / "state"),
        "INCANTA__SKILLS__DIR": str(tmp_path / "skills"),
        "INCANTA__WATCHERS__DESKTOP_NOTIFY": "false",
        "INCANTA__WATCHERS__NOTIFICATIONS__ENABLED": "false",
        "INCANTA__MEMORY__MIGRATE_LEGACY": "false",
        "INCANTA_CONFIG": str(tmp_path / "none.toml"),
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    reset_config()
    from incanta import memory

    memory.get_store.cache_clear()
    import incanta.skills.loader as loader

    loader._LIB = None
    yield tmp_path
    reset_config()
    memory.get_store.cache_clear()
    loader._LIB = None


@pytest.fixture
def ctx():
    from incanta.core.context import ToolContext

    async def yes(prompt, risk):
        c.asked.append(prompt)
        return True

    c = ToolContext(confirm_fn=yes, origin="test", mode="normal")
    c.asked = []  # type: ignore[attr-defined]
    return c
