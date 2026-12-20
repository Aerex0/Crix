"""Key names, combos and shared helpers for input backends.

One table maps friendly names (what an LLM or user says: ``ctrl``, ``enter``,
``volumeup``, ``!``) to a :class:`Key` holding the Linux evdev keycode (for
ydotool, from ``linux/input-event-codes.h``), the X keysym name (for wtype and
xdotool) and whether shift is needed on a US layout.

    parse_combo("ctrl+shift+t") -> [Key(ctrl), Key(shift), Key(t)]
    ydotool_args("ctrl+c")      -> ["29:1", "46:1", "46:0", "29:0"]
"""

from __future__ import annotations

import string
from dataclasses import dataclass


class InputError(RuntimeError):
    """Input injection failed; the message is meant to be spoken/shown to the user."""


@dataclass(frozen=True)
class Key:
    code: int              # evdev keycode
    keysym: str            # X keysym name
    shift: bool = False    # needs shift on a US layout (e.g. "!" = shift+1)
    modifier: bool = False

    def __repr__(self) -> str:  # pragma: no cover - debug nicety
        return f"Key({self.keysym})"


KEYS: dict[str, Key] = {}


def _add(names: str | list[str], code: int, keysym: str, shift: bool = False, modifier: bool = False) -> None:
    k = Key(code, keysym, shift, modifier)
    for n in [names] if isinstance(names, str) else names:
        KEYS[n.lower()] = k


# Letters and digits ----------------------------------------------------------
_LETTER_CODES = dict(zip("qwertyuiop", range(16, 26))) | dict(zip("asdfghjkl", range(30, 39))) | dict(zip("zxcvbnm", range(44, 51)))
for ch, code in _LETTER_CODES.items():
    _add(ch, code, ch)
for i, d in enumerate("1234567890"):
    _add(d, 2 + i, d)

# Modifiers --------------------------------------------------------------------
_add(["ctrl", "control", "leftctrl", "lctrl", "ctl", "primary"], 29, "Control_L", modifier=True)
_add(["rightctrl", "rctrl"], 97, "Control_R", modifier=True)
_add(["shift", "leftshift", "lshift"], 42, "Shift_L", modifier=True)
_add(["rightshift", "rshift"], 54, "Shift_R", modifier=True)
_add(["alt", "leftalt", "lalt", "option"], 56, "Alt_L", modifier=True)
_add(["altgr", "rightalt", "ralt"], 100, "ISO_Level3_Shift", modifier=True)
_add(["super", "meta", "win", "windows", "logo", "cmd", "command", "mod4", "leftmeta", "lsuper"], 125, "Super_L", modifier=True)
_add(["rightmeta", "rsuper", "rightsuper"], 126, "Super_R", modifier=True)

# Editing / whitespace -------------------------------------------------------------
_add(["return", "enter", "ret", "cr", "newline"], 28, "Return")
_add(["escape", "esc"], 1, "Escape")
_add(["backspace", "bksp", "bs"], 14, "BackSpace")
_add("tab", 15, "Tab")
_add(["space", "spacebar", " "], 57, "space")
_add(["insert", "ins"], 110, "Insert")
_add(["delete", "del"], 111, "Delete")

# Navigation ---------------------------------------------------------------------
_add(["up", "uparrow", "arrowup"], 103, "Up")
_add(["down", "downarrow", "arrowdown"], 108, "Down")
_add(["left", "leftarrow", "arrowleft"], 105, "Left")
_add(["right", "rightarrow", "arrowright"], 106, "Right")
_add("home", 102, "Home")
_add("end", 107, "End")
_add(["pageup", "pgup", "prior"], 104, "Prior")
_add(["pagedown", "pgdn", "next"], 109, "Next")

# Locks / system -----------------------------------------------------------------
_add(["capslock", "caps"], 58, "Caps_Lock")
_add("numlock", 69, "Num_Lock")
_add("scrolllock", 70, "Scroll_Lock")
_add(["print", "printscreen", "prtsc", "sysrq", "screenshot"], 99, "Print")
_add(["pause", "break"], 119, "Pause")
_add(["menu", "compose", "contextmenu", "apps"], 127, "Menu")

# Function keys F1-F24 ---------------------------------------------------------------
_F_CODES = [59, 60, 61, 62, 63, 64, 65, 66, 67, 68, 87, 88, 183, 184, 185, 186, 187, 188, 189, 190, 191, 192, 193, 194]
for i, code in enumerate(_F_CODES, start=1):
    _add(f"f{i}", code, f"F{i}")

# Punctuation (US layout) ------------------------------------------------------------
_PUNCT = [
    (["minus", "-", "hyphen", "dash"], 12, "minus", False),
    (["equal", "equals", "="], 13, "equal", False),
    (["leftbrace", "bracketleft", "["], 26, "bracketleft", False),
    (["rightbrace", "bracketright", "]"], 27, "bracketright", False),
    (["semicolon", ";"], 39, "semicolon", False),
    (["apostrophe", "quote", "'"], 40, "apostrophe", False),
    (["grave", "backtick", "`"], 41, "grave", False),
    (["backslash", "\\"], 43, "backslash", False),
    (["comma", ","], 51, "comma", False),
    (["dot", "period", "."], 52, "period", False),
    (["slash", "/"], 53, "slash", False),
    (["underscore", "_"], 12, "underscore", True),
    (["plus", "+"], 13, "plus", True),
    (["braceleft", "{"], 26, "braceleft", True),
    (["braceright", "}"], 27, "braceright", True),
    (["colon", ":"], 39, "colon", True),
    (["quotedbl", "doublequote", '"'], 40, "quotedbl", True),
    (["tilde", "asciitilde", "~"], 41, "asciitilde", True),
    (["bar", "pipe", "|"], 43, "bar", True),
    (["less", "lessthan", "<"], 51, "less", True),
    (["greater", "greaterthan", ">"], 52, "greater", True),
    (["question", "questionmark", "?"], 53, "question", True),
    (["exclam", "exclamation", "!"], 2, "exclam", True),
    (["at", "@"], 3, "at", True),
    (["numbersign", "hash", "#"], 4, "numbersign", True),
    (["dollar", "$"], 5, "dollar", True),
    (["percent", "%"], 6, "percent", True),
    (["asciicircum", "caret", "^"], 7, "asciicircum", True),
    (["ampersand", "&"], 8, "ampersand", True),
    (["asterisk", "star", "*"], 9, "asterisk", True),
    (["parenleft", "("], 10, "parenleft", True),
    (["parenright", ")"], 11, "parenright", True),
]
for names, code, sym, sh in _PUNCT:
    _add(names, code, sym, sh)

# Numpad ---------------------------------------------------------------------------
for d, code in zip("0123456789", [82, 79, 80, 81, 75, 76, 77, 71, 72, 73]):
    _add([f"kp{d}", f"kp_{d}", f"numpad{d}"], code, f"KP_{d}")
_add(["kpminus", "kp_subtract"], 74, "KP_Subtract")
_add(["kpplus", "kp_add"], 78, "KP_Add")
_add(["kpasterisk", "kpmultiply", "kp_multiply"], 55, "KP_Multiply")
_add(["kpslash", "kpdivide", "kp_divide"], 98, "KP_Divide")
_add(["kpenter", "kp_enter"], 96, "KP_Enter")
_add(["kpdot", "kp_decimal"], 83, "KP_Decimal")

# XF86 media / hardware keys ---------------------------------------------------------
_XF86 = [
    (["mute", "audiomute", "volumemute"], 113, "XF86AudioMute"),
    (["volumedown", "audiolowervolume", "voldown"], 114, "XF86AudioLowerVolume"),
    (["volumeup", "audioraisevolume", "volup"], 115, "XF86AudioRaiseVolume"),
    (["micmute", "audiomicmute"], 248, "XF86AudioMicMute"),
    (["playpause", "audioplay", "play"], 164, "XF86AudioPlay"),
    (["audiopause"], 201, "XF86AudioPause"),
    (["stopcd", "audiostop", "stop"], 166, "XF86AudioStop"),
    (["previoussong", "audioprev", "prev", "previous"], 165, "XF86AudioPrev"),
    (["nextsong", "audionext", "next_track", "nexttrack"], 163, "XF86AudioNext"),
    (["rewind", "audiorewind"], 168, "XF86AudioRewind"),
    (["fastforward", "audioforward"], 208, "XF86AudioForward"),
    (["brightnessup", "monbrightnessup"], 225, "XF86MonBrightnessUp"),
    (["brightnessdown", "monbrightnessdown"], 224, "XF86MonBrightnessDown"),
    (["kbdillumup", "kbdbrightnessup"], 230, "XF86KbdBrightnessUp"),
    (["kbdillumdown", "kbdbrightnessdown"], 229, "XF86KbdBrightnessDown"),
    (["calculator", "calc"], 140, "XF86Calculator"),
    (["mail"], 155, "XF86Mail"),
    (["homepage", "www"], 172, "XF86HomePage"),
    (["search"], 217, "XF86Search"),
    (["explorer", "mycomputer"], 144, "XF86Explorer"),
    (["back", "browserback"], 158, "XF86Back"),
    (["forward", "browserforward"], 159, "XF86Forward"),
    (["refresh", "reload"], 173, "XF86Reload"),
    (["sleep"], 142, "XF86Sleep"),
    (["wakeup"], 143, "XF86WakeUp"),
    (["power", "poweroff"], 116, "XF86PowerOff"),
    (["eject"], 161, "XF86Eject"),
    (["wlan", "wifi"], 238, "XF86WLAN"),
    (["bluetooth"], 237, "XF86Bluetooth"),
    (["touchpadtoggle"], 0x212, "XF86TouchpadToggle"),
    (["display", "switchvideomode"], 227, "XF86Display"),
    (["tools", "config"], 171, "XF86Tools"),
    (["favorites", "bookmarks"], 156, "XF86Favorites"),
    (["media", "audiomedia"], 226, "XF86AudioMedia"),
]
for names, code, sym in _XF86:
    _add(names + [sym.lower(), sym.lower().replace("xf86", "")], code, sym)

# Keysym name -> key, so X-style names ("BackSpace", "Prior", "KP_Enter") work too.
for _k in list(KEYS.values()):
    KEYS.setdefault(_k.keysym.lower(), _k)

MODIFIER_ORDER = ["ctrl", "alt", "shift", "super"]


def lookup(name: str) -> Key:
    raw = name
    n = name.strip().lower().replace(" ", "")
    if n.startswith("<") and n.endswith(">") and len(n) > 2:
        n = n[1:-1]
    if n in KEYS:
        return KEYS[n]
    if len(raw) == 1 and raw in string.ascii_uppercase:
        return KEYS[raw.lower()]
    n2 = n.replace("_", "").replace("-", "")
    if n2 in KEYS:
        return KEYS[n2]
    raise InputError(f"unknown key {name!r} (try names like ctrl, alt, shift, super, enter, esc, tab, f5, volumeup, a, 1, comma)")


def split_combo(combo: str) -> list[str]:
    """'ctrl + shift + t' -> ['ctrl','shift','t'];  'ctrl++' -> ['ctrl','+'];  '+' -> ['+']."""
    s = combo.strip()
    if not s:
        raise InputError("empty key combo")
    if s == "+":
        return ["+"]
    parts: list[str] = []
    buf = ""
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "+" and buf.strip():
            parts.append(buf.strip())
            buf = ""
        elif ch == "+" and not buf.strip():
            # A literal "+" key (e.g. the second + in "ctrl++").
            parts.append("+")
            if i + 1 < len(s) and s[i + 1] == "+":
                i += 1
        else:
            buf += ch
        i += 1
    if buf.strip():
        parts.append(buf.strip())
    return parts


def parse_combo(combo: str) -> list[Key]:
    """Resolve a combo into keys, modifiers first, adding shift for shifted symbols."""
    keys = [lookup(p) for p in split_combo(combo)]
    mods = [k for k in keys if k.modifier]
    rest = [k for k in keys if not k.modifier]
    shift = KEYS["shift"]
    if any(k.shift for k in rest) and shift not in mods:
        mods.append(shift)
    return mods + rest


def split_sequence(keys: str) -> list[str]:
    """'ctrl+a Delete, ctrl+s' -> ['ctrl+a', 'Delete', 'ctrl+s']. Spaces around '+' are allowed."""
    import re

    cleaned = re.sub(r"\s*\+\s*(?=\S)", "+", keys.strip())
    return [c for c in re.split(r"[\s,]+", cleaned) if c]


def ydotool_args(combo: str) -> list[str]:
    keys = parse_combo(combo)
    return [f"{k.code}:1" for k in keys] + [f"{k.code}:0" for k in reversed(keys)]


def xdotool_combo(combo: str) -> str:
    keys = parse_combo(combo)
    mods = [k for k in keys if k.modifier]
    rest = [k for k in keys if not k.modifier]
    # xdotool applies shift itself for shifted keysyms; drop an implicit shift.
    if any(k.shift for k in rest) and not any(p.lower() in ("shift", "lshift", "leftshift") for p in split_combo(combo)):
        mods = [m for m in mods if m.keysym != "Shift_L"]
    return "+".join(k.keysym for k in mods + rest)


_WTYPE_MOD = {"Control_L": "ctrl", "Control_R": "ctrl", "Shift_L": "shift", "Shift_R": "shift", "Alt_L": "alt",
              "ISO_Level3_Shift": "altgr", "Super_L": "logo", "Super_R": "logo"}


def wtype_args(combo: str) -> list[str]:
    keys = parse_combo(combo)
    explicit_shift = any(p.lower() in ("shift", "lshift", "leftshift", "rshift", "rightshift") for p in split_combo(combo))
    mods = []
    for k in keys:
        if k.modifier:
            m = _WTYPE_MOD[k.keysym]
            if m == "shift" and not explicit_shift:
                continue  # wtype sends the shifted keysym directly
            if m not in mods:
                mods.append(m)
    rest = [k for k in keys if not k.modifier]
    args: list[str] = []
    for m in mods:
        args += ["-M", m]
    for k in rest:
        args += ["-k", k.keysym]
    for m in reversed(mods):
        args += ["-m", m]
    return args


def is_plain_ascii(text: str) -> bool:
    """True if every char can be typed on a US keymap by ydotool."""
    return all(ch in string.printable for ch in text)


__all__ = [
    "KEYS",
    "InputError",
    "Key",
    "is_plain_ascii",
    "lookup",
    "parse_combo",
    "split_combo",
    "split_sequence",
    "wtype_args",
    "xdotool_combo",
    "ydotool_args",
]
