"""Latency timelines built from bus events."""

from __future__ import annotations

import json

import pytest

from incanta.core import clock as clk
from incanta.core.events import EventBus


class FakeTime:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t

    def step(self, ms: float) -> None:
        self.t += ms / 1000.0


@pytest.fixture
def setup(tmp_path):
    bus = EventBus()
    now = FakeTime()
    writer = clk.RunWriter(tmp_path, "run-a")
    c = clk.Clock(bus, writer=writer, now=now).attach()
    return bus, now, c, tmp_path


def voice_turn(bus, now, *, llm=True):
    bus.emit("speech_end")
    now.step(300)
    bus.emit("transcript", text="click send", final=True)
    bus.emit("state", state="thinking")
    if llm:
        now.step(900)
        bus.emit("llm_first_token")
        now.step(100)
        bus.emit("line_dispatched", line="press 12")
    now.step(5)
    bus.emit("tool_call", name="press", args={}, risk=1)
    now.step(20)
    bus.emit("input_posted")
    now.step(150)
    bus.emit("screen_reacted")
    now.step(25)
    bus.emit("reply", text="Sent.", final=False)
    now.step(200)
    bus.emit("tts_started")
    bus.emit("reply", text="Sent.", final=True)
    now.step(10)
    bus.emit("state", state="idle")


def test_full_voice_turn_clocks(setup):
    bus, now, c, _ = setup
    voice_turn(bus, now)
    assert len(c.turns) == 1
    rec = c.turns[0]
    assert rec["text"] == "click send"
    assert rec["clocks"] == {
        "stt": 300.0, "think": 900.0, "dispatch": 100.0, "input": 25.0,
        "react": 150.0, "reply": 1700.0, "total": 1710.0,
    }
    assert rec["tools"] == ["press"]
    assert rec["lines"] == ["press 12"]
    assert rec["fast_path"] is False
    assert list(rec["marks"])[0] == "speech_end"


def test_fast_path_turn_has_no_think(setup):
    bus, now, c, _ = setup
    voice_turn(bus, now, llm=False)
    rec = c.turns[0]
    assert rec["fast_path"] is True
    assert rec["clocks"]["think"] is None
    assert rec["clocks"]["dispatch"] == 5.0


def test_text_turn_without_speech(setup):
    bus, now, c, _ = setup
    bus.emit("state", state="thinking")
    now.step(50)
    bus.emit("tool_call", name="set_volume")
    bus.emit("reply", text="Volume 50%.", final=False)
    bus.emit("state", state="idle")
    rec = c.turns[0]
    assert rec["clocks"]["stt"] is None
    assert rec["clocks"]["reply"] == 50.0


def test_progress_and_dictation_ignored(setup):
    bus, now, c, _ = setup
    bus.emit("transcript", text="hello world", final=True, mode="dictation")
    bus.emit("transcript", text="partial", final=False)
    assert c.current is None
    bus.emit("state", state="thinking")
    bus.emit("reply", text="Opening settings", final=False, progress=True)
    assert "first_reply" not in c.current.marks


def test_idle_without_activity_writes_nothing(setup):
    bus, now, c, tmp = setup
    bus.emit("speech_end")
    bus.emit("state", state="idle")
    c.close()
    assert not c.turns
    assert not (tmp / "run-a.jsonl").exists()


def test_new_speech_closes_previous_turn(setup):
    bus, now, c, _ = setup
    bus.emit("speech_end")
    bus.emit("transcript", text="one", final=True)
    now.step(100)
    bus.emit("speech_end")
    assert len(c.turns) == 1 and c.turns[0]["text"] == "one"


def test_explicit_turn_ids_split(setup):
    bus, now, c, _ = setup
    bus.emit("llm_first_token", turn_id="a")
    now.step(10)
    bus.emit("llm_first_token", turn_id="b")
    assert c.turns[0]["turn_id"] == "a"
    assert c.current.turn_id == "b"


def test_payload_t_overrides_clock(setup):
    bus, now, c, _ = setup
    bus.emit("speech_end", t=50.0)
    bus.emit("transcript_final", text="x", t=50.25)
    bus.emit("state", state="idle", t=51.0)
    assert c.turns[0]["clocks"]["stt"] == 250.0


def test_runs_written_and_replayed(setup, capsys, monkeypatch):
    bus, now, c, tmp = setup
    voice_turn(bus, now)
    voice_turn(bus, now, llm=False)
    path = tmp / "run-a.jsonl"
    lines = [json.loads(x) for x in path.read_text().splitlines()]
    assert lines[0]["type"] == "run" and len(lines) == 3
    turns = clk.load_run(path)
    assert len(turns) == 2

    monkeypatch.setattr(clk, "runs_dir", lambda: tmp)
    assert clk.main(["last"]) == 0
    out = capsys.readouterr().out
    assert "click send" in out and "p50 ms" in out
    assert clk.main(["run-"]) == 0
    assert clk.main(["nope"]) == 1
    assert clk.main(["--list"]) == 0
    assert "run-a" in capsys.readouterr().out


def test_percentile_and_summary():
    assert clk.percentile([], 50) is None
    assert clk.percentile([10], 95) == 10
    assert clk.percentile([1, 2, 3, 4], 50) == 2.5
    assert clk.percentile(range(1, 101), 95) == 95.0
    turns = [{"clocks": {"stt": 100.0, "think": None}}, {"clocks": {"stt": 300.0, "think": 50.0}}]
    s = clk.summarize(turns, keys=("stt", "think"))
    assert s["stt"] == {"n": 2, "p50": 200.0, "p95": 290.0}
    assert s["think"]["n"] == 1


def test_prune_keeps_recent(tmp_path):
    for i in range(5):
        (tmp_path / f"r{i}.jsonl").write_text("{}\n")
    clk._prune(tmp_path, keep=2)
    assert len(list(tmp_path.glob("*.jsonl"))) == 2


def test_install_respects_config(tmp_path, monkeypatch):
    from incanta.config import reset_config

    monkeypatch.setenv("INCANTA_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.setenv("INCANTA__TELEMETRY__ENABLED", "false")
    reset_config()
    clk.uninstall()
    try:
        assert clk.install(EventBus()) is None
        monkeypatch.setenv("INCANTA__TELEMETRY__ENABLED", "true")
        monkeypatch.setenv("INCANTA__PATHS__STATE_DIR", str(tmp_path / "state"))
        reset_config()
        c = clk.install(EventBus())
        assert c is not None and clk.install() is c and clk.get_clock() is c
    finally:
        clk.uninstall()
        reset_config()


def test_logged_lines_are_cut_to_eighty_characters(setup):
    bus, now, c, _ = setup
    bus.emit("state", state="thinking")
    bus.emit("line_dispatched", line='type #3 "' + "x" * 200 + '"')
    bus.emit("state", state="idle")
    assert len(c.turns[0]["lines"][0]) == 80
