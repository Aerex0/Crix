import pytest


@pytest.fixture
def tmp_state(tmp_path, monkeypatch):
    """Point Crix's state/cache dirs at a temp dir and reset the cached config."""
    from crix.config import reset_config

    monkeypatch.setenv("CRIX__PATHS__STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CRIX__PATHS__CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("CRIX_CONFIG", str(tmp_path / "none.toml"))
    reset_config()
    yield tmp_path
    reset_config()
