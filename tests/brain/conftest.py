"""Shared fixtures for brain tests: isolated registry, context, config and fake LLM."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Literal

import pytest

from incanta.config import reset_config
from incanta.core.context import ToolContext
from incanta.core.events import EventBus
from incanta.core.tools import Risk, ToolRegistry, ToolResult, tool


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("INCANTA_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.setenv("INCANTA__PATHS__CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("INCANTA__PATHS__STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("INCANTA__PRIVACY__ASK_CONSENT", "false")  # tests that need the question turn it on
    monkeypatch.setenv("INCANTA__PATHS__DATA_DIR", str(tmp_path / "data"))  # app maps, notes
    reset_config()
    from incanta.skills import appmaps

    monkeypatch.setattr(appmaps, "focused_app", lambda: None)  # never the real desktop
    import incanta.brain.prompt as prompt

    monkeypatch.setattr(prompt, "build_system_prompt", lambda ctx=None, **kw: "You are Incanta (test).")
    yield
    reset_config()


@pytest.fixture
def registry() -> ToolRegistry:
    reg = ToolRegistry()

    @tool(registry=reg, category="audio", risk=Risk.LOW)
    def set_volume(percent: int) -> str:
        """Set volume."""
        return f"Volume set to {percent}%."

    @tool(registry=reg, category="audio", risk=Risk.LOW)
    def change_volume(delta: int) -> str:
        """Change volume."""
        return f"Volume changed by {delta}."

    @tool(registry=reg, category="audio", risk=Risk.LOW)
    def mute(muted: bool = True) -> str:
        """Mute."""
        return "Muted." if muted else "Unmuted."

    @tool(registry=reg, category="media", risk=Risk.LOW)
    def media_control(action: Literal["play", "pause", "toggle", "next", "previous"]) -> str:
        """Media."""
        return f"Media {action}."

    @tool(registry=reg, category="desktop", risk=Risk.LOW)
    def switch_workspace(workspace: str) -> str:
        """Workspace."""
        return f"Workspace {workspace}."

    @tool(registry=reg, category="desktop", risk=Risk.LOW)
    def open_app(name: str) -> str:
        """Open app."""
        return f"Opened {name}."

    @tool(registry=reg, category="basics")
    def get_time() -> str:
        """Time."""
        return "It's 9:41 AM."

    @tool(registry=reg, category="basics")
    def calculate(expression: str) -> str:
        """Calc."""
        from incanta.tools.basics import safe_eval

        return f"{expression} = {safe_eval(expression)}"

    @tool(registry=reg, category="screen")
    def take_screenshot() -> ToolResult:
        """Screenshot."""
        return ToolResult(ok=True, output="Screenshot taken.", image=b"\x89PNG fake")

    return reg


@pytest.fixture
def stop_key_bound(monkeypatch):
    """Pretend the kill switch has a stop key, so drive mode is available."""
    from incanta.core import killswitch, modes  # noqa: F401 - killswitch installs its probe on import

    monkeypatch.setattr(modes, "_stop_key_probe", lambda: (True, "test"))


@pytest.fixture
def ctx(stop_key_bound) -> ToolContext:
    """Trusted session in drive mode: screen-mode lines may click and type."""
    return ToolContext(mode="trusted", bus=EventBus(), audit_path=None, origin="test", state={"act_mode": "drive"})


# -- fake LLM ---------------------------------------------------------------


from brain_fakes import FakeLLM, call_chunks, text_chunks  # noqa: E402,F401
