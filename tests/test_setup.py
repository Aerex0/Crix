from __future__ import annotations

import pytest

from incanta import setup as setup_mod


@pytest.fixture(autouse=True)
def _no_session(monkeypatch):
    for var in ("HYPRLAND_INSTANCE_SIGNATURE", "SWAYSOCK"):
        monkeypatch.delenv(var, raising=False)


def _fake_run(calls: list[list[str]], replies: dict[tuple[str, ...], str] | None = None):
    def run(argv: list[str]) -> str:
        calls.append(list(argv))
        return (replies or {}).get(tuple(argv), "")

    return run


def test_hyprland_legacy_writes_conf_and_sources_it_once(tmp_path):
    cfg = tmp_path / "config"
    (cfg / "hypr").mkdir(parents=True)
    main = cfg / "hypr" / "hyprland.conf"
    main.write_text("# mine\n")
    calls: list[list[str]] = []
    out: list[str] = []

    assert setup_mod.setup_hotkeys("hyprland", config_home=cfg, run=_fake_run(calls), out=out.append) == 0
    written = (cfg / "hypr" / "incanta.conf").read_text()
    assert " ptt start" in written
    assert "ptt stop" in written
    assert "overlay --open-input" in written
    assert main.read_text().count("incanta.conf") == 1

    out.clear()
    assert setup_mod.setup_hotkeys("hyprland", config_home=cfg, run=_fake_run(calls), out=out.append) == 0
    assert main.read_text().count("incanta.conf") == 1


def test_hyprland_lua_writes_hl_binds(tmp_path):
    cfg = tmp_path / "config"
    (cfg / "hypr").mkdir(parents=True)
    main = cfg / "hypr" / "hyprland.lua"
    main.write_text("-- mine\n")

    assert setup_mod.setup_hotkeys("hyprland", config_home=cfg, run=_fake_run([]), out=lambda _: None) == 0
    written = (cfg / "hypr" / "incanta.lua").read_text()
    assert "hl.bind" in written and "release = true" in written and "ptt start" in written
    assert f'dofile("{cfg / "hypr" / "incanta.lua"}")' in main.read_text()


def test_hyprland_existing_manual_binds_are_left_alone(tmp_path):
    cfg = tmp_path / "config"
    (cfg / "hypr").mkdir(parents=True)
    main = cfg / "hypr" / "hyprland.lua"
    main.write_text('hl.bind("SUPER + space", hl.dsp.exec_cmd("incanta ptt start"))\n')
    out: list[str] = []

    assert setup_mod.setup_hotkeys("hyprland", config_home=cfg, run=_fake_run([]), out=out.append) == 0
    assert not (cfg / "hypr" / "incanta.lua").exists()
    assert "already bound" in out[0]


def test_hyprland_dry_run_writes_nothing(tmp_path):
    cfg = tmp_path / "config"
    (cfg / "hypr").mkdir(parents=True)
    (cfg / "hypr" / "hyprland.conf").write_text("# mine\n")

    assert setup_mod.setup_hotkeys("hyprland", config_home=cfg, dry_run=True, run=_fake_run([]), out=lambda _: None) == 0
    assert not (cfg / "hypr" / "incanta.conf").exists()
    assert "incanta.conf" not in (cfg / "hypr" / "hyprland.conf").read_text()


def test_sway_writes_include_file(tmp_path):
    cfg = tmp_path / "config"
    (cfg / "sway").mkdir(parents=True)
    main = cfg / "sway" / "config"
    main.write_text("set $mod Mod4\n")

    assert setup_mod.setup_hotkeys("sway", config_home=cfg, run=_fake_run([]), out=lambda _: None) == 0
    written = (cfg / "sway" / "incanta.conf").read_text()
    assert "bindsym $mod+space exec" in written
    assert "bindsym --release $mod+space exec" in written
    assert f"include {cfg / 'sway' / 'incanta.conf'}" in main.read_text()


def test_gnome_sets_custom_keybindings_and_frees_super_space():
    schema = setup_mod.GNOME_SCHEMA
    wm = "org.gnome.desktop.wm.keybindings"
    replies = {
        ("gsettings", "get", schema, "custom-keybindings"): "['/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom0/']",
        ("gsettings", "get", wm, "switch-input-source"): "['<Super>space']",
    }
    calls: list[list[str]] = []
    out: list[str] = []

    assert setup_mod.setup_hotkeys("gnome", run=_fake_run(calls, replies), out=out.append) == 0
    joined = [" ".join(c) for c in calls]
    assert any("custom-keybindings/custom0" in j and "incanta-ptt" in j for j in joined)
    assert any(j.endswith("binding <Super>space") for j in joined)
    assert any(j.endswith("command incanta ptt") or " ptt" in j for j in joined)
    assert any(c[:4] == ["gsettings", "set", wm, "switch-input-source"] and "<Super>space" not in c[4] for c in calls)
    assert any("switch-input-source" in m for m in out)


def test_gnome_dry_run_sets_nothing():
    calls: list[list[str]] = []
    replies = {
        ("gsettings", "get", setup_mod.GNOME_SCHEMA, "custom-keybindings"): "@as []",
        ("gsettings", "get", "org.gnome.desktop.wm.keybindings", "switch-input-source"): "['<Super>space']",
    }
    assert setup_mod.setup_hotkeys("gnome", dry_run=True, run=_fake_run(calls, replies), out=lambda _: None) == 0
    assert all(c[1] == "get" for c in calls)


def test_kde_prints_lines_and_writes_nothing(tmp_path):
    out: list[str] = []
    assert setup_mod.setup_hotkeys("kde", config_home=tmp_path, run=_fake_run([]), out=out.append) == 1
    assert any("ptt start" in m for m in out)
    assert not list(tmp_path.rglob("*"))


# ------------------------------------------------------------------ models


@pytest.fixture
def fake_downloads(monkeypatch):
    from incanta import config

    seen = {"whisper": [], "files": [], "silero": 0}

    monkeypatch.setattr("incanta.voice.stt._cuda_available", lambda: False)
    monkeypatch.setattr(setup_mod, "_download_whisper", lambda name: seen["whisper"].append(name))
    monkeypatch.setattr("incanta.voice.models.ensure_file", lambda name, url, **kw: seen["files"].append(name))
    monkeypatch.setattr("incanta.voice.vad.ensure_silero_model", lambda: seen.__setitem__("silero", seen["silero"] + 1))
    config.reset_config()
    yield seen
    config.reset_config()


def test_download_models_defaults(fake_downloads):
    assert setup_mod.download_models(report=lambda _: None) == []
    assert fake_downloads["whisper"] == ["base.en", "tiny.en"]
    assert fake_downloads["files"] == ["kokoro-v1.0.onnx", "voices-v1.0.bin"]
    assert fake_downloads["silero"] == 1


def test_download_models_reports_failure_and_continues(monkeypatch, fake_downloads):
    def flaky(name):
        fake_downloads["whisper"].append(name)
        if name == "tiny.en":
            raise RuntimeError("offline")

    monkeypatch.setattr(setup_mod, "_download_whisper", flaky)
    failures = setup_mod.download_models(report=lambda _: None)
    assert len(failures) == 1 and "tiny.en" in failures[0]
    assert fake_downloads["files"]


def test_download_models_skips_local_stt_and_wake(monkeypatch, fake_downloads):
    monkeypatch.setenv("INCANTA__VOICE__STT__MODEL", "/models/mine")
    monkeypatch.setenv("INCANTA__VOICE__WAKEWORD__ENGINE", "none")
    from incanta import config

    config.reset_config()
    assert setup_mod.download_models(report=lambda _: None) == []
    assert fake_downloads["whisper"] == []


def test_cli_setup_dispatch_and_usage(capsys):
    from incanta import cli

    assert "setup" in cli.COMMANDS
    assert setup_mod.main([]) == 2
    assert setup_mod.main(["bogus"]) == 2
    assert setup_mod.main(["hotkeys", "--desktop", "kde"]) == 1
    assert "ptt start" in capsys.readouterr().out
