import asyncio
import io
import json
import sys
import types
import wave

import numpy as np
import pytest
from aiohttp.test_utils import TestClient, TestServer

from incanta.core.events import BUS
from incanta.ui import server


class Fake:
    def __init__(self):
        self.said: list[str] = []
        self.interrupted = 0

    async def submit(self, text):
        self.said.append(text)

    def interrupt(self):
        self.interrupted += 1


async def make_client(fake, token=None):
    app = server.make_app(fake.submit, fake.interrupt, token=token)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


async def test_index_state_tools_audit(tmp_state):
    from incanta.core.tools import REGISTRY, Risk, tool

    @tool(risk=Risk.MEDIUM, category="testcat")
    def ui_test_tool(name: str) -> str:
        """A test tool.

        Args:
            name: Who.
        """
        return name

    audit = tmp_state / "state" / "audit.jsonl"
    audit.parent.mkdir(parents=True, exist_ok=True)
    audit.write_text("\n".join(json.dumps({"ts": i, "tool": f"t{i}", "risk": 1, "ok": True}) for i in range(10)) + "\n")

    fake = Fake()
    client = await make_client(fake)
    try:
        r = await client.get("/")
        assert r.status == 200
        html = await r.text()
        assert "<canvas id=\"orb\"" in html and "http" not in html.split("<script>")[0].replace("http://www.w3.org", "")

        r = await client.get("/api/state")
        st = await r.json()
        assert st["state"] in ("idle", "listening", "thinking", "acting", "speaking", "error")
        assert "version" in st

        r = await client.get("/api/tools")
        tools = (await r.json())["tools"]
        t = next(t for t in tools if t["name"] == "ui_test_tool")
        assert t["risk"] == 2 and t["risk_name"] == "medium" and t["category"] == "testcat"

        r = await client.get("/api/audit?limit=3")
        entries = (await r.json())["entries"]
        assert [e["tool"] for e in entries] == ["t7", "t8", "t9"]
    finally:
        REGISTRY.unregister("ui_test_tool")
        await client.close()


async def test_websocket_roundtrip(tmp_state):
    from incanta.core.confirm import BROKER

    fake = Fake()
    client = await make_client(fake)
    try:
        ws = await client.ws_connect("/ws")
        hello = json.loads((await ws.receive()).data)
        assert hello["kind"] == "hello"

        BUS.emit("state", state="thinking")
        BUS.emit("tool_call", name="set_volume", args={"percent": 30}, risk=1)
        kinds = []
        for _ in range(2):
            kinds.append(json.loads((await asyncio.wait_for(ws.receive(), 2)).data))
        assert kinds[0]["kind"] == "state" and kinds[0]["state"] == "thinking"
        assert kinds[1]["name"] == "set_volume"

        await ws.send_str(json.dumps({"type": "say", "text": "hello incanta"}))
        ack = json.loads((await asyncio.wait_for(ws.receive(), 2)).data)
        assert ack == {"type": "ack", "ok": True}
        await asyncio.sleep(0.05)
        assert fake.said == ["hello incanta"]

        waiter = asyncio.create_task(BROKER.wait("delete x", 3, timeout=5))
        await asyncio.sleep(0.01)
        await ws.send_str(json.dumps({"type": "confirm", "approved": True}))
        assert await asyncio.wait_for(waiter, 2) is True
        assert json.loads((await asyncio.wait_for(ws.receive(), 2)).data)["ok"] is True

        await ws.send_str(json.dumps({"type": "interrupt"}))
        assert json.loads((await asyncio.wait_for(ws.receive(), 2)).data)["type"] == "ack"
        assert fake.interrupted == 1

        await ws.send_str("not json")
        bad = json.loads((await asyncio.wait_for(ws.receive(), 2)).data)
        assert bad["ok"] is False
        await ws.close()
    finally:
        BUS.emit("state", state="idle")
        await client.close()


async def test_rest_actions_and_sse(tmp_state):
    fake = Fake()
    client = await make_client(fake)
    try:
        r = await client.post("/api/say", json={"text": "open firefox"})
        assert (await r.json())["ok"] is True
        r = await client.post("/api/say", json={"text": "  "})
        assert r.status == 400
        r = await client.post("/api/interrupt")
        assert (await r.json())["ok"]
        r = await client.post("/api/confirm", json={"approved": False})
        assert (await r.json())["ok"] is False  # nothing pending
        await asyncio.sleep(0.05)
        assert fake.said == ["open firefox"] and fake.interrupted == 1

        r = await client.get("/events?once=1")
        assert r.headers["Content-Type"].startswith("text/event-stream")
        body = await r.text()
        assert body.startswith("data: ") and json.loads(body[6:].strip())["kind"] == "hello"
    finally:
        await client.close()


async def test_token_auth(tmp_state):
    fake = Fake()
    client = await make_client(fake, token="s3cret")
    try:
        assert (await client.get("/api/state")).status == 401
        assert (await client.get("/")).status == 401
        assert (await client.get("/api/state?token=wrong")).status == 401
        r = await client.get("/?token=s3cret")
        assert r.status == 200 and "incanta_token" in r.cookies
        assert (await client.get("/api/state", headers={"Authorization": "Bearer s3cret"})).status == 200
        assert (await client.get("/api/state", headers={"X-Incanta-Token": "s3cret"})).status == 200
    finally:
        await client.close()


async def test_start_refuses_lan_without_token():
    with pytest.raises(ValueError):
        await server.start(Fake().submit, None, host="0.0.0.0", port=0)


def _wav(seconds=0.5, rate=8000) -> bytes:
    t = np.arange(int(seconds * rate)) / rate
    pcm = (np.sin(2 * np.pi * 440 * t) * 8000).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def test_decode_wav_without_ffmpeg(monkeypatch):
    monkeypatch.setattr(server.shutil, "which", lambda _: None)
    audio = server.decode_audio(_wav())
    assert audio.dtype == np.float32 and abs(len(audio) - 8000) < 5
    with pytest.raises(ValueError):
        server.decode_audio(b"\x1aE\xdf\xa3 webm")


async def test_audio_endpoint(tmp_state, monkeypatch):
    got = {}

    class FakeSTT:
        def transcribe(self, audio):
            got["n"] = len(audio)
            return "pause the music"

    mod = types.ModuleType("incanta.voice.stt")
    mod.get_stt = lambda: FakeSTT()
    monkeypatch.setitem(sys.modules, "incanta.voice.stt", mod)
    fake = Fake()
    client = await make_client(fake)
    try:
        r = await client.post("/api/audio", data=_wav(), headers={"Content-Type": "audio/wav"})
        j = await r.json()
        assert j == {"ok": True, "text": "pause the music"}
        await asyncio.sleep(0.05)
        assert fake.said == ["pause the music"] and got["n"] > 1000
        r = await client.post("/api/audio", data=b"")
        assert r.status == 400
    finally:
        await client.close()


def test_state_tracker():
    from incanta.core.events import EventBus

    bus = EventBus()
    tr = server.StateTracker()
    tr.attach(bus)
    bus.emit("state", state="listening")
    bus.emit("confirm", id="c1", prompt="rm x", risk=3)
    assert tr.snapshot()["pending_confirm"]["prompt"] == "rm x"
    bus.emit("confirm_result", id="c1", approved=False)
    bus.emit("reply", text="Done.", final=True)
    snap = tr.snapshot()
    assert snap["state"] == "listening" and snap["pending_confirm"] is None and snap["last_reply"] == "Done."
    tr.detach()


async def test_confirm_answers_the_countdown_by_id(tmp_state):
    from incanta.core.confirm import BROKER

    client = await make_client(Fake())
    events = []
    try:
        first = asyncio.ensure_future(BROKER.countdown("Press Send", 5, emit=lambda k, **d: events.append((k, d))))
        second = asyncio.ensure_future(BROKER.countdown("Press Delete", 5, emit=lambda k, **d: events.append((k, d))))
        await asyncio.sleep(0.01)
        ids = [d["id"] for k, d in events if k == "confirm_countdown"]
        r = await client.post("/api/confirm", json={"approved": True, "id": ids[1], "how": "now"})
        assert (await r.json())["ok"] is True
        assert await asyncio.wait_for(second, 1) is True and not first.done()
        r = await client.post("/api/confirm", json={"approved": False, "id": ids[0]})
        assert await asyncio.wait_for(first, 1) is False
    finally:
        BROKER.cancel_all()
        await client.close()


async def test_ui_action_reaches_the_overlay(tmp_state):
    client = await make_client(Fake())
    seen = []
    unsubscribe = BUS.subscribe(lambda ev: seen.append(ev.data.get("action")), {"ui"})
    try:
        r = await client.post("/api/ui", json={"action": "open_input"})
        assert (await r.json())["ok"] is True
        r = await client.post("/api/ui", json={"action": "format_disk"})
        assert r.status == 400
        assert seen == ["open_input"]
    finally:
        unsubscribe()
        await client.close()
