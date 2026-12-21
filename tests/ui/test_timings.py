"""The dashboard's latency timings endpoint."""

from __future__ import annotations

from aiohttp.test_utils import TestClient, TestServer

from incanta.core import clock
from incanta.core.events import EventBus
from incanta.ui import server


async def make_client():
    async def submit(text):
        return None

    client = TestClient(TestServer(server.make_app(submit, lambda: None)))
    await client.start_server()
    return client


async def test_timings_from_last_run_then_live_clock(tmp_state):
    client = await make_client()
    try:
        r = await client.get("/api/timings")
        j = await r.json()
        assert j["turns"] == [] and j["clocks"] == list(clock.CLOCKS)

        w = clock.RunWriter(clock.runs_dir(), "r1")
        w.write({"text": "mute", "clocks": {"stt": 200.0}, "tools": ["mute"], "marks": {}})
        j = await (await client.get("/api/timings")).json()
        assert j["turns"][0]["text"] == "mute" and j["summary"]["stt"]["p50"] == 200.0

        bus = EventBus()
        live = clock.install(bus, record=False)
        try:
            bus.emit("state", state="thinking")
            bus.emit("tool_call", name="get_time")
            bus.emit("state", state="idle")
            j = await (await client.get("/api/timings?limit=5")).json()
            assert [t["tools"] for t in j["turns"]] == [["get_time"]]
        finally:
            clock.uninstall()
        assert live is not None

        html = await (await client.get("/")).text()
        assert 'data-view="timings"' in html and "/api/timings" in html
    finally:
        await client.close()
