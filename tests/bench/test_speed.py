"""The offline speed benchmark: scenarios, summaries and the rendered report."""

from __future__ import annotations

import json

import pytest

from incanta.bench import main as bench_main
from incanta.bench import speed
from incanta.config import reset_config

ZERO = dict(stt_ms=0, ttft_ms=0, tps=0, vision_ms=0, tts_ms=0, ack_ms=0, react_ms=0, capture_ms=0, system_ms=0, jitter=0)


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("INCANTA_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.setenv("INCANTA__PATHS__STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("INCANTA__PATHS__DATA_DIR", str(tmp_path / "data"))
    reset_config()
    yield
    reset_config()


async def test_every_scenario_succeeds_with_instant_stand_ins():
    runs = await speed.run_all(speed.Params(runs=1, **ZERO))
    by = {r["scenario"]: r for r in runs}
    assert set(by) == {s.name for s in speed.SCENARIOS}
    assert all(r["success"] for r in runs), [(r["scenario"], r["reply"], r["tools"]) for r in runs]
    assert by["instant"]["model_calls"] == 0 and by["compound"]["model_calls"] == 0
    assert by["compound"]["tools"] == ["run_steps", "bluetooth", "media_control"]
    assert by["click"]["model_calls"] == 2 and by["pixels"]["model_calls"] == 3
    assert by["pixels"]["images"] == 2 and by["click"]["images"] == 0
    assert by["pixels"]["tokens_in"] > by["click"]["tokens_in"]
    assert "screen_reacted" in by["click"]["marks"]
    assert by["answer"]["reply"].startswith("The capital of France")


async def test_timings_follow_the_stand_ins():
    p = speed.Params(runs=1, **{**ZERO, "stt_ms": 40, "ttft_ms": 60, "system_ms": 10, "tts_ms": 20})
    runs = await speed.run_all(p, ["instant", "system"])
    inst, sys_ = runs
    assert 45 <= inst["marks"]["input_posted"] < 120
    assert inst["clocks"]["stt"] >= 35
    # one model call before the action, a second before the spoken reply
    assert 105 <= sys_["marks"]["input_posted"] < 250
    assert sys_["marks"]["first_audio"] >= 40 + 60 + 10 + 60 + 20 - 5


def test_summary_and_markdown():
    runs = [
        {"scenario": "click", "marks": {"input_posted": 100.0, "first_audio": 300.0, "done": 310.0},
         "model_calls": 2, "tokens_in": 2000, "images": 0, "success": True},
        {"scenario": "click", "marks": {"input_posted": 200.0, "first_audio": 400.0, "done": 410.0},
         "model_calls": 2, "tokens_in": 2000, "images": 0, "success": False},
        {"scenario": "pixels", "marks": {"input_posted": 900.0, "first_audio": 1200.0, "done": 1300.0},
         "model_calls": 3, "tokens_in": 6000, "images": 2, "success": True},
    ]
    rows = speed.summarize_runs(runs)
    assert rows[0]["scenario"] == "click" and rows[0]["action"] == (150.0, 195.0) and rows[0]["success"] == "1/2"
    md = speed.markdown_table(rows)
    assert "| click | accessibility | 150 / 195 |" in md
    assert "done p50 1300 → 360 ms" in speed._compare(rows)


def test_save_and_render(tmp_path):
    p = speed.Params(runs=1)
    runs = [{"scenario": "instant", "marks": {"input_posted": 340.0, "first_audio": 500.0, "done": 500.0},
             "model_calls": 0, "tokens_in": 0, "images": 0, "success": True}]
    raw = speed.save_raw("x", "Title X", "A note.", "incanta bench speed", p, runs, tmp_path / "benchmarks")
    assert json.loads(raw.read_text())["params"]["runs"] == 1
    text = speed.render(tmp_path / "benchmarks", tmp_path / "BENCHMARKS.md")
    assert (tmp_path / "BENCHMARKS.md").read_text() == text
    assert "### Title X" in text and "A note." in text and "(benchmarks/speed-x.json)" in text
    assert "| instant | fast path | 340 / 340 |" in text


def test_measuring_args_drop_labels():
    argv = ["--runs", "5", "--label", "a", "--title=T", "--note", "n n", "--ttft-ms", "0"]
    assert speed._measuring_args(argv) == ["--runs", "5", "--ttft-ms", "0"]


def test_cli_dispatch(monkeypatch, tmp_path, capsys):
    seen = {}

    async def fake_run_all(p, names=None):
        seen["p"], seen["names"] = p, names
        return [{"scenario": "instant", "marks": {"input_posted": 1.0, "first_audio": 2.0, "done": 2.0},
                 "model_calls": 0, "tokens_in": 0, "images": 0, "success": True}]

    monkeypatch.setattr(speed, "run_all", fake_run_all)
    assert bench_main(["speed", "--runs", "2", "--scenario", "instant", "--label", "t", "--dir", str(tmp_path / "b")]) == 0
    assert seen["p"].runs == 2 and seen["names"] == ["instant"]
    assert (tmp_path / "b" / "speed-t.json").exists()
    assert bench_main(["speed", "--render", "--dir", str(tmp_path / "b")]) == 0
    assert (tmp_path / "BENCHMARKS.md").exists()
    assert "instant" in capsys.readouterr().out
