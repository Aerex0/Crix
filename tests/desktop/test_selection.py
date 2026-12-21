"""Adapter detection, input backend selection and backend command lines (subprocess mocked)."""

import subprocess
from types import SimpleNamespace

import pytest

from incanta import config
from incanta.desktop import detect_adapter_name, get_desktop
from incanta.input import NullInput, choose_backend, make_backend
from incanta.input.keys import InputError


@pytest.mark.parametrize(
    "env,expected",
    [
        ({"HYPRLAND_INSTANCE_SIGNATURE": "x", "XDG_SESSION_TYPE": "wayland"}, "hyprland"),
        ({"SWAYSOCK": "/run/sway.sock"}, "sway"),
        ({"XDG_CURRENT_DESKTOP": "ubuntu:GNOME"}, "gnome"),
        ({"XDG_CURRENT_DESKTOP": "KDE"}, "kde"),
        ({"KDE_FULL_SESSION": "true"}, "kde"),
        ({"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0", "XDG_CURRENT_DESKTOP": "XFCE"}, "x11"),
        ({"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-1", "XDG_CURRENT_DESKTOP": "river"}, "generic"),
    ],
)
def test_detect(monkeypatch, env, expected):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert detect_adapter_name() == expected


def test_config_override(monkeypatch):
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "x")
    monkeypatch.setenv("INCANTA__DESKTOP__ADAPTER", "generic")
    config.reset_config()
    assert get_desktop().name == "generic"


def _which(available):
    return lambda name: f"/usr/bin/{name}" if name in available else None


def test_choose_ydotool_with_daemon(monkeypatch, tmp_path):
    monkeypatch.setattr("shutil.which", _which({"ydotool", "wtype"}))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    (tmp_path / "run" / ".ydotool_socket").touch()
    assert choose_backend() == "ydotool"


def test_choose_wtype_when_daemon_down(monkeypatch):
    monkeypatch.setattr("shutil.which", _which({"ydotool", "wtype"}))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    assert choose_backend() == "wtype"


def test_choose_xdotool_on_x11(monkeypatch):
    monkeypatch.setattr("shutil.which", _which({"xdotool", "ydotool"}))
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    assert choose_backend() == "xdotool"


def test_choose_ydotool_without_daemon_and_nothing_else(monkeypatch):
    monkeypatch.setattr("shutil.which", _which({"ydotool"}))
    assert choose_backend() == "ydotool"


def test_choose_none(monkeypatch):
    monkeypatch.setattr("shutil.which", _which(set()))
    assert choose_backend() == "none"
    with pytest.raises(InputError, match="install ydotool"):
        make_backend("none").key("ctrl+c")
    assert isinstance(make_backend("none"), NullInput)


def test_forced_backend():
    assert choose_backend("xdotool") == "xdotool"


class Recorder:
    def __init__(self, rc=0, stderr=""):
        self.calls = []
        self.rc, self.stderr = rc, stderr

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        return SimpleNamespace(returncode=self.rc, stdout="", stderr=self.stderr)


@pytest.fixture
def ydo(monkeypatch, tmp_path):
    from incanta.input.ydotool import YdotoolInput

    monkeypatch.setattr("shutil.which", _which({"ydotool"}))
    (tmp_path / "run" / ".ydotool_socket").touch()
    rec = Recorder()
    monkeypatch.setattr(subprocess, "run", rec)
    moves = []
    pasted = []
    inp = YdotoolInput(type_delay_ms=4, move_cursor=lambda x, y: moves.append((x, y)), paste=pasted.append)
    return inp, rec, moves, pasted


def test_ydotool_commands(ydo, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    inp, rec, moves, pasted = ydo
    inp.key("ctrl+c")
    inp.type_text("hello")
    inp.type_text("héllo")
    inp.click(100, 200, "right", 2)
    inp.scroll("down", 3)
    inp.scroll("up", 2)
    assert rec.calls[0] == ["ydotool", "key", "--key-delay", "12", "29:1", "46:1", "46:0", "29:0"]
    assert rec.calls[1] == ["ydotool", "type", "--key-delay", "4", "--", "hello"]
    assert pasted == ["héllo"]                      # non-ASCII goes through the clipboard
    assert moves == [(100, 200)]                    # pointer warped by the desktop, not uinput
    assert rec.calls[2] == ["ydotool", "click", "--repeat", "2", "--next-delay", "60", "0xc1"]
    assert rec.calls[3] == ["ydotool", "mousemove", "--wheel", "--", "0", "-3"]
    assert rec.calls[4] == ["ydotool", "mousemove", "--wheel", "--", "0", "2"]


def test_ydotool_daemon_hint(monkeypatch):
    from incanta.input.ydotool import YdotoolInput

    monkeypatch.setattr("shutil.which", _which({"ydotool"}))
    with pytest.raises(InputError, match="systemctl --user enable --now ydotool"):
        YdotoolInput().key("a")


def test_wtype_and_xdotool_commands(monkeypatch):
    from incanta.input.wtype import WtypeInput
    from incanta.input.xdotool import XdotoolInput

    monkeypatch.setattr("shutil.which", _which({"wtype", "xdotool"}))
    rec = Recorder()
    monkeypatch.setattr(subprocess, "run", rec)
    w = WtypeInput()
    w.type_text("héllo 👍")
    w.key("ctrl+shift+t")
    with pytest.raises(InputError, match="ydotool"):
        w.click(1, 2)
    x = XdotoolInput()
    x.key("super+1")
    x.scroll("down", 2)
    assert rec.calls[0] == ["wtype", "-d", "6", "--", "héllo 👍"]
    assert rec.calls[1] == ["wtype", "-M", "ctrl", "-M", "shift", "-k", "t", "-m", "shift", "-m", "ctrl"]
    assert rec.calls[2] == ["xdotool", "key", "--clearmodifiers", "Super_L+1"]
    assert rec.calls[3] == ["xdotool", "click", "--repeat", "2", "--delay", "20", "5"]
