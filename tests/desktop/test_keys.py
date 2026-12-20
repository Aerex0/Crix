import pytest

from incanta.input.keys import (
    KEYS,
    InputError,
    is_plain_ascii,
    lookup,
    split_combo,
    split_sequence,
    wtype_args,
    xdotool_combo,
    ydotool_args,
)


def test_ctrl_c():
    assert ydotool_args("ctrl+c") == ["29:1", "46:1", "46:0", "29:0"]


def test_case_and_spaces():
    assert ydotool_args("Ctrl + Shift + T") == ["29:1", "42:1", "20:1", "20:0", "42:0", "29:0"]


def test_modifiers_first():
    assert ydotool_args("t+ctrl")[:1] == ["29:1"]


def test_shifted_symbol_adds_shift():
    assert ydotool_args("!") == ["42:1", "2:1", "2:0", "42:0"]
    assert ydotool_args("ctrl+?") == ["29:1", "42:1", "53:1", "53:0", "42:0", "29:0"]


def test_plus_key():
    assert split_combo("ctrl++") == ["ctrl", "+"]
    assert split_combo("+") == ["+"]
    assert ydotool_args("ctrl+plus") == ydotool_args("ctrl++")


@pytest.mark.parametrize(
    "name,code",
    [("f1", 59), ("f12", 88), ("f13", 183), ("f24", 194), ("XF86AudioPlay", 164), ("volumeup", 115),
     ("XF86MonBrightnessUp", 225), ("Return", 28), ("enter", 28), ("BackSpace", 14), ("Prior", 104),
     ("super", 125), ("A", 30), ("comma", 51), ("kp_enter", 96), ("micmute", 248), ("Escape", 1)],
)
def test_lookup(name, code):
    assert lookup(name).code == code


def test_unknown_key_message():
    with pytest.raises(InputError, match="unknown key"):
        lookup("hyperjump")


def test_xdotool_and_wtype():
    assert xdotool_combo("ctrl+shift+t") == "Control_L+Shift_L+t"
    assert xdotool_combo("super+1") == "Super_L+1"
    assert xdotool_combo("ctrl+!") == "Control_L+exclam"
    assert wtype_args("ctrl+c") == ["-M", "ctrl", "-k", "c", "-m", "ctrl"]
    assert wtype_args("super+Return") == ["-M", "logo", "-k", "Return", "-m", "logo"]
    assert wtype_args("XF86AudioMute") == ["-k", "XF86AudioMute"]


def test_sequence():
    assert split_sequence("ctrl+a Delete, ctrl + s") == ["ctrl+a", "Delete", "ctrl+s"]


def test_ascii():
    assert is_plain_ascii("hello, world!\n")
    assert not is_plain_ascii("héllo")
    assert not is_plain_ascii("👍")


def test_table_size():
    assert len(KEYS) > 250
