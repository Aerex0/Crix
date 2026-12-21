import pytest

import incanta.tools.apps  # noqa: F401 - registers the tools
from incanta.config import reset_config


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("INCANTA_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.setenv("INCANTA__PATHS__DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("INCANTA__PATHS__STATE_DIR", str(tmp_path / "state"))
    reset_config()
    from incanta.brain import channels

    channels.reset_store()
    yield
    channels.reset_store()
    reset_config()
