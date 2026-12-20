import asyncio

from incanta.voice import ptt


async def test_socket_roundtrip(tmp_path):
    path = tmp_path / "v.sock"
    got = []

    async def handler(cmd):
        got.append(cmd)
        return "listening"

    server = await ptt.serve(handler, path)
    try:
        reply = await asyncio.to_thread(ptt.send, "toggle", path)
        assert reply == "listening" and got == ["toggle"]
        bad = await asyncio.to_thread(ptt.send, "explode", path)
        assert "unknown" in bad
    finally:
        server.close()
        await server.wait_closed()


def test_main_reports_not_running(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(ptt, "socket_path", lambda: tmp_path / "missing.sock")
    assert ptt.main(["status"]) == 1
    assert ptt.main(["bogus"]) == 2
