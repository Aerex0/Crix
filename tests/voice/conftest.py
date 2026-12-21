"""Voice test config: isolated settings. Fakes live in voicefakes.py."""

from __future__ import annotations

import os

import pytest



@pytest.fixture(autouse=True)
def _isolated_config(monkeypatch, tmp_path):
    """Ignore the user's config file; keep the real model cache."""
    from incanta import config

    monkeypatch.setenv("INCANTA_CONFIG", str(tmp_path / "none.toml"))
    for key in list(os.environ):
        if key.startswith("INCANTA__"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("INCANTA__PATHS__STATE_DIR", str(tmp_path / "state"))
    config.reset_config()
    yield
    config.reset_config()
