"""Parsing fixtures for hyprctl, swaymsg, gdbus (GNOME), wmctrl, xrandr, kscreen, KWin."""

import json

from incanta.desktop.generic import parse_wlr_randr, parse_xrandr_listmonitors
from incanta.desktop.gnome import (
    gsettings_accel_to_combo,
    parse_display_config,
    parse_gdbus_string,
    parse_window_calls,
)
from incanta.desktop.hyprland import lua_str, parse_client, parse_monitor
from incanta.desktop.kde import parse_kscreen, parse_kwin_list
from incanta.desktop.sway import parse_outputs, parse_tree
from incanta.desktop.x11 import parse_wmctrl, parse_wmctrl_desktops

HYPR_CLIENT = {
    "address": "0x557ceaca3ea0", "mapped": True, "hidden": False, "at": [81, 31], "size": [1808, 1018],
    "workspace": {"id": 8, "name": "8"}, "floating": False, "monitor": 0, "class": "foot",
    "title": "fish", "initialClass": "foot", "pid": 34068, "xwayland": False, "fullscreen": 0, "focusHistoryID": 0,
}


def test_hypr_client():
    w = parse_client(HYPR_CLIENT, "0x557ceaca3ea0")
    assert (w.id, w.app_id, w.workspace, w.pid, w.focused) == ("0x557ceaca3ea0", "foot", 8, 34068, True)
    assert (w.x, w.y, w.width, w.height, w.floating, w.fullscreen) == (81, 31, 1808, 1018, False, False)
    special = parse_client(HYPR_CLIENT | {"workspace": {"id": -98, "name": "special:special"}, "fullscreen": 2}, "other")
    assert special.workspace == "special:special" and special.fullscreen and not special.focused


def test_hypr_monitor_scale_and_transform():
    m = parse_monitor({"name": "DP-1", "width": 3840, "height": 2160, "x": 1920, "y": 0, "scale": 1.5, "transform": 0, "focused": True})
    assert (m.width, m.height, m.x, m.scale, m.focused) == (2560, 1440, 1920, 1.5, True)
    r = parse_monitor({"name": "HDMI", "width": 1920, "height": 1080, "scale": 1, "transform": 1})
    assert (r.width, r.height) == (1080, 1920)


def test_lua_str():
    assert lua_str('a"b\\c\n') == '"a\\"b\\\\c\\n"'
    assert lua_str(3) == '"3"'


SWAY_TREE = {
    "type": "root", "nodes": [
        {"type": "output", "name": "eDP-1", "nodes": [
            {"type": "workspace", "name": "2", "nodes": [
                {"type": "con", "id": 10, "name": "Mozilla Firefox", "app_id": "firefox", "pid": 100, "focused": True,
                 "rect": {"x": 0, "y": 0, "width": 960, "height": 1080}, "nodes": [], "fullscreen_mode": 0},
                {"type": "con", "id": 11, "name": None, "nodes": [
                    {"type": "con", "id": 12, "name": "xterm", "app_id": None, "pid": 101,
                     "window_properties": {"class": "XTerm"}, "rect": {"x": 960, "y": 0, "width": 960, "height": 1080}, "nodes": []},
                ]},
            ], "floating_nodes": [
                {"type": "floating_con", "id": 13, "name": "pavucontrol", "app_id": "pavucontrol", "pid": 102, "nodes": [],
                 "rect": {"x": 100, "y": 100, "width": 400, "height": 300}},
            ]},
        ]},
    ],
}


def test_sway_tree():
    wins = {w.id: w for w in parse_tree(SWAY_TREE)}
    assert set(wins) == {"10", "12", "13"}
    assert wins["10"].focused and wins["10"].workspace == 2 and wins["10"].app_id == "firefox"
    assert wins["12"].app_id == "xterm"
    assert wins["13"].floating


def test_sway_outputs():
    mons = parse_outputs([{"name": "eDP-1", "active": True, "focused": True, "scale": 2.0,
                           "rect": {"x": 0, "y": 0, "width": 1440, "height": 900}}, {"name": "off", "active": False}])
    assert len(mons) == 1 and mons[0].width == 1440 and mons[0].scale == 2.0


def test_gdbus_string_window_calls():
    payload = [{"wm_class": "Firefox", "pid": 5, "id": 123, "focus": True, "title": "It's \"quoted\"", "window_type": 0},
               {"wm_class": "gnome-shell", "id": 9, "window_type": 4}]
    js = json.dumps(payload)
    gv = "('" + js.replace("\\", "\\\\").replace("'", "\\'") + "',)"
    parsed = json.loads(parse_gdbus_string(gv))
    assert parsed == payload
    wins = parse_window_calls(parsed)
    assert len(wins) == 1 and wins[0].app_id == "firefox" and wins[0].focused and wins[0].title == 'It\'s "quoted"'


DISPLAY_STATE = (
    "(uint32 5, [(('eDP-1', 'CMN', '0x1521', '0x00000000'), "
    "[('1920x1080@60.000', 1920, 1080, 60.0, 1.0, [1.0, 1.25], {'is-preferred': <true>}), "
    "('2880x1800@120.000', 2880, 1800, 120.0, 2.0, [1.0, 1.5, 2.0], {'is-current': <true>})], "
    "{'is-builtin': <true>, 'display-name': <'Built-in display'>}), "
    "(('HDMI-1', 'DEL', 'U2720Q', 'ABC'), [('3840x2160@60.000', 3840, 2160, 60.0, 1.5, [1.0, 1.5], "
    "{'is-current': <true>, 'is-preferred': <true>})], {'display-name': <'Dell'>})], "
    "[(0, 0, 2.0, uint32 0, true, [('eDP-1', 'CMN', '0x1521', '0x00000000')], @a{sv} {}), "
    "(1440, 0, 1.5, uint32 0, false, [('HDMI-1', 'DEL', 'U2720Q', 'ABC')], @a{sv} {})], "
    "{'layout-mode': <uint32 1>, 'supports-changing-layout-mode': <true>})"
)


def test_gnome_display_config():
    mons = {m.name: m for m in parse_display_config(DISPLAY_STATE)}
    assert (mons["eDP-1"].width, mons["eDP-1"].height, mons["eDP-1"].scale, mons["eDP-1"].focused) == (1440, 900, 2.0, True)
    assert (mons["HDMI-1"].width, mons["HDMI-1"].height, mons["HDMI-1"].x) == (2560, 1440, 1440)


def test_gsettings_accel():
    assert gsettings_accel_to_combo("<Super>Home") == "super+Home"
    assert gsettings_accel_to_combo("<Primary><Alt>Right") == "ctrl+alt+Right"


def test_wmctrl():
    text = (
        "0x03a00003  0 1234   10  20  800 600  firefox.Firefox  host Mozilla Firefox\n"
        "0x04200007  1 2222   0   0   400 300  xterm.XTerm  host  ~ \n"
        "0x01200001 -1 999    0   0   1920 30  polybar.Polybar  host polybar\n"
    )
    wins = parse_wmctrl(text, active_id=0x03A00003)
    assert wins[0].app_id == "firefox" and wins[0].focused and wins[0].workspace == 1 and wins[0].title == "Mozilla Firefox"
    assert wins[1].workspace == 2 and not wins[1].focused
    assert wins[2].workspace == "sticky"
    desks = parse_wmctrl_desktops("0  * DG: 1920x1080  VP: 0,0  WA: 0,0 1920x1080  Web\n1  - DG: 1920x1080  VP: N/A  WA: 0,0 1920x1080  Code\n")
    assert desks == [{"id": 1, "name": "Web", "focused": True}, {"id": 2, "name": "Code", "focused": False}]


def test_xrandr_and_wlr_randr():
    mons = parse_xrandr_listmonitors("Monitors: 2\n 0: +*eDP-1 1920/344x1080/194+0+0  eDP-1\n 1: +HDMI-1 2560/597x1440/336+1920+0  HDMI-1\n")
    assert [(m.name, m.width, m.x, m.focused) for m in mons] == [("eDP-1", 1920, 0, True), ("HDMI-1", 2560, 1920, False)]
    wl = parse_wlr_randr([{"name": "DP-1", "enabled": True, "scale": 2.0, "position": {"x": 0, "y": 0}, "transform": "normal",
                           "modes": [{"width": 3840, "height": 2160, "current": True}]}])
    assert (wl[0].width, wl[0].height) == (1920, 1080)


def test_kde_parsers():
    wins = parse_kwin_list([{"id": "{abc}", "title": "Dolphin", "app": "org.kde.dolphin", "pid": 7, "focused": True,
                             "x": 0, "y": 0, "width": 800, "height": 600, "desktop": 2}])
    assert wins[0].app_id == "org.kde.dolphin" and wins[0].workspace == 2 and wins[0].focused
    mons = parse_kscreen({"outputs": [{"name": "eDP-1", "enabled": True, "connected": True, "currentModeId": "1",
                                       "modes": [{"id": "1", "size": {"width": 2560, "height": 1600}}], "scale": 2,
                                       "pos": {"x": 0, "y": 0}, "rotation": 1, "priority": 1}]})
    assert (mons[0].width, mons[0].height, mons[0].focused) == (1280, 800, True)
