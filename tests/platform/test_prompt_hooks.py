"""The system prompt carries the channel order, and notes and saved paths for the focused app only."""

from __future__ import annotations

from appmap_fakes import search_table

from incanta.brain import prompt
from incanta.core.context import ToolContext
from incanta.memory.app_notes import get_notes
from incanta.skills.appmaps import ExecutedStep, record_success


import pytest


@pytest.fixture(autouse=True)
def _quiet_desktop(monkeypatch):
    monkeypatch.setitem(prompt._CACHE, "desktop", (1e18, "Desktop: test"))


def _prompt(app=None):
    ctx = ToolContext()
    if app:
        ctx.state["active_app"] = app
    return prompt.build_system_prompt(ctx)


def test_channels_notes_and_saved_paths_follow_the_focused_app():
    get_notes().add("firefox", "always open links in a new tab")
    t = search_table()
    record_success("search for cats", "firefox", [
        ExecutedStep("press", element=t.get(2), table=t),
        ExecutedStep("type", element=t.get(2), table=t, text="cats"),
    ])
    text = _prompt("firefox")
    assert "Channels, cheapest first" in text
    assert "always open links in a new tab" in text
    assert "Saved paths in firefox" in text

    other = _prompt("thunderbird")
    assert "new tab" not in other and "Saved paths" not in other
    assert "Channels, cheapest first" in _prompt()
