"""Shared fixtures for perception tests: a fake AT-SPI helper and a fake input backend."""

from __future__ import annotations

import copy

import pytest

from incanta.perception import atspi

from perception_fixtures import SNAPSHOT, WINDOW, FakeClient, FakeInput  # noqa: E402,F401



@pytest.fixture
def fake_atspi(monkeypatch):
    client = FakeClient()
    atspi.set_client(client)
    monkeypatch.setattr(atspi, "active_window", lambda: WINDOW)
    monkeypatch.setattr(atspi, "list_windows", lambda: [WINDOW])
    monkeypatch.setattr(atspi, "enabled", lambda: True)
    yield client
    atspi.set_client(None)


@pytest.fixture(autouse=True)
def quick_settle(monkeypatch):
    """Screen tools wait for a reaction; tests never start a real frame ring or grab the screen."""
    import incanta.tools.screen as ts
    from incanta.perception.settle import Settle

    calls = []

    async def settle(ctx, since, timeout=2.0):
        calls.append((since, timeout))
        return Settle(True, 30, "atspi")

    monkeypatch.setattr(ts, "wait_settle", settle)
    return calls


@pytest.fixture
def fake_input(monkeypatch):
    inp = FakeInput()
    monkeypatch.setattr(atspi, "_input", lambda: inp)
    try:
        import incanta.tools.screen as ts

        monkeypatch.setattr(ts, "_input", lambda: inp)
    except Exception:  # noqa: BLE001
        pass
    return inp


@pytest.fixture
def no_ocr(monkeypatch):
    from incanta.perception import screen

    monkeypatch.setattr(screen, "ocr_available", lambda: (False, "tesseract is not installed"))
