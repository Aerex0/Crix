"""Brightness (brightnessctl / ddcutil), night light and do-not-disturb."""

from __future__ import annotations

import os
import re

from incanta.system import _util
from incanta.system._util import CommandError

# ---------------------------------------------------------------------------
# Brightness
# ---------------------------------------------------------------------------


def _backlight() -> str | None:
    if not _util.which("brightnessctl"):
        return None
    p = _util.run(["brightnessctl", "-m", "-c", "backlight", "info"])
    if p.ok and p.out.strip():
        return p.out.strip().splitlines()[0].split(",")[0]
    return None


def _ddc_enabled() -> bool:
    mode = _util.cfg("display.ddcutil", "auto")
    return bool(mode) and mode != "false" and _util.which("ddcutil") is not None


def get_brightness() -> int:
    dev = _backlight()
    if dev:
        out = _util.check(["brightnessctl", "-m", "-d", dev, "info"])
        m = re.search(r",(\d+)%,", out)
        if m:
            return int(m.group(1))
    if _ddc_enabled():
        out = _util.check(["ddcutil", "getvcp", "10", "--brief"], timeout=15)
        m = re.search(r"C\s+(\d+)\s+(\d+)", out)
        if m:
            return round(int(m.group(1)) * 100 / max(int(m.group(2)), 1))
    raise CommandError("I can't find a screen whose brightness I can control (need brightnessctl or ddcutil).")


def set_brightness(percent: int, record: bool = True) -> int:
    floor = int(_util.cfg("display.min_brightness", 5))
    percent = max(floor, min(int(percent), 100))
    prev = None
    if record:
        try:
            prev = get_brightness()
        except CommandError:
            pass
    dev = _backlight()
    if dev:
        _util.check(["brightnessctl", "-q", "-d", dev, "set", f"{percent}%"])
    elif _ddc_enabled():
        _util.check(["ddcutil", "setvcp", "10", str(percent)], timeout=15)
    else:
        raise CommandError("I can't find a screen whose brightness I can control (need brightnessctl or ddcutil).")
    if record and prev is not None:
        from incanta.safety import undo

        undo.record("brightness", f"brightness change to {percent}%", previous=prev)
    return percent


def change_brightness(delta: int) -> int:
    return set_brightness(get_brightness() + int(delta))


def undo_brightness(data: dict) -> str:
    return f"Brightness back to {set_brightness(int(data['previous']), record=False)}%."


def set_keyboard_backlight(level: int | None = None, on: bool | None = None) -> str:
    _util.need("brightnessctl")
    p = _util.run(["brightnessctl", "-m", "-l", "-c", "leds"])
    kbd = next((ln.split(",")[0] for ln in p.out.splitlines() if "kbd_backlight" in ln), None)
    if not kbd:
        raise CommandError("No keyboard backlight found.")
    if level is None:
        level = 100 if on or on is None else 0
    _util.check(["brightnessctl", "-q", "-d", kbd, "set", f"{max(0, min(level, 100))}%"])
    return kbd


# ---------------------------------------------------------------------------
# Night light
# ---------------------------------------------------------------------------

def _desktop() -> str:
    return (os.environ.get("XDG_CURRENT_DESKTOP", "") + ":" + os.environ.get("DESKTOP_SESSION", "")).lower()


def night_light(on: bool, temperature: int | None = None) -> str:
    """Returns the backend used."""
    temp = int(temperature or _util.cfg("display.night_light_temperature", 4000))
    temp = max(1500, min(temp, 6500))
    pref = str(_util.cfg("display.night_light_backend", "auto"))
    desk = _desktop()

    def use(name: str) -> bool:
        return pref in ("auto", name)

    if use("gnome") and "gnome" in desk and _util.which("gsettings"):
        schema = "org.gnome.settings-daemon.plugins.color"
        _util.check(["gsettings", "set", schema, "night-light-enabled", "true" if on else "false"])
        if on:
            _util.check(["gsettings", "set", schema, "night-light-temperature", f"uint32 {temp}"])
            _util.run(["gsettings", "set", schema, "night-light-schedule-automatic", "false"])
        return "gnome"
    if use("hyprsunset") and _util.which("hyprsunset") and os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        running = _util.run(["pgrep", "-x", "hyprsunset"]).ok
        if running:
            p = _util.run(["hyprctl", "hyprsunset", "temperature", str(temp)] if on else ["hyprctl", "hyprsunset", "identity"])
            if p.ok and "error" not in p.out.lower() and "couldn't" not in (p.out + p.err).lower():
                return "hyprsunset"
            _util.run(["pkill", "-x", "hyprsunset"])
        if on:
            _util.spawn(["hyprsunset", "-t", str(temp)])
        return "hyprsunset"
    for name, start in (("wlsunset", ["wlsunset", "-t", str(temp), "-T", str(temp + 1)]),
                        ("gammastep", ["gammastep", "-P", "-O", str(temp)])):
        if use(name) and _util.which(name):
            _util.run(["pkill", "-x", name])
            if on:
                _util.spawn(start)
            return name
    raise CommandError("No night-light tool found (install hyprsunset, wlsunset or gammastep).")


# ---------------------------------------------------------------------------
# Do not disturb
# ---------------------------------------------------------------------------

def do_not_disturb(on: bool | None = None) -> tuple[bool, str]:
    """on=None queries. Returns (state, backend)."""
    if _util.which("swaync-client") and _util.run(["pgrep", "-x", "swaync"]).ok:
        if on is not None:
            _util.check(["swaync-client", "--dnd-on" if on else "--dnd-off", "-sw"])
        out = _util.run(["swaync-client", "-D", "-sw"]).out.strip()
        return out == "true", "swaync"
    if _util.which("makoctl") and _util.run(["pgrep", "-x", "mako"]).ok:
        if on is True:
            _util.check(["makoctl", "mode", "-a", "do-not-disturb"])
        elif on is False:
            _util.check(["makoctl", "mode", "-r", "do-not-disturb"])
        return "do-not-disturb" in _util.run(["makoctl", "mode"]).out, "mako"
    if _util.which("dunstctl") and _util.run(["pgrep", "-x", "dunst"]).ok:
        if on is not None:
            _util.check(["dunstctl", "set-paused", "true" if on else "false"])
        return _util.run(["dunstctl", "is-paused"]).out.strip() == "true", "dunst"
    if "gnome" in _desktop() and _util.which("gsettings"):
        key = ["org.gnome.desktop.notifications", "show-banners"]
        if on is not None:
            _util.check(["gsettings", "set", *key, "false" if on else "true"])
        return _util.run(["gsettings", "get", *key]).out.strip() == "false", "gnome"
    if "kde" in _desktop() and _util.which("qdbus"):
        raise CommandError("Do-not-disturb on KDE isn't supported yet.")
    raise CommandError("Your notification daemon doesn't support do-not-disturb control "
                       "(supported: swaync, mako, dunst, GNOME).")
