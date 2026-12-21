from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """No user config, no live compositor, a fresh kill switch per test."""
    from incanta import config
    from incanta.core import killswitch
    from incanta.desktop import reset_desktop
    from incanta.input import reset_input

    monkeypatch.setenv("INCANTA_CONFIG", str(tmp_path / "none.toml"))
    for var in ("HYPRLAND_INSTANCE_SIGNATURE", "SWAYSOCK", "XDG_CURRENT_DESKTOP", "DISPLAY", "WAYLAND_DISPLAY",
                "YDOTOOL_SOCKET"):
        monkeypatch.delenv(var, raising=False)
    for k in [k for k in __import__("os").environ if k.startswith("INCANTA__")]:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    (tmp_path / "run").mkdir()
    config.reset_config()
    reset_desktop()
    reset_input()
    killswitch.use_killswitch(None)
    yield
    killswitch.use_killswitch(None)
    config.reset_config()
    reset_desktop()
    reset_input()
