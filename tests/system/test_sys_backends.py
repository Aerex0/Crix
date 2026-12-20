"""System backends with subprocess mocked (see conftest.FakeRun)."""

import datetime as dt
from types import SimpleNamespace

import pytest

from incanta.system import _util, audio, bluetooth, display, media, network, notifications, packages, power, processes
from incanta.system import files as F
from incanta.system._util import CommandError

WPCTL_STATUS = """PipeWire 'pipewire-0' [1.6.12, u@h, cookie:1]
 └─ Clients:
        32. xdg-desktop-portal                  [1.6.12, u@h, pid:5588]

Audio
 ├─ Devices:
 │      44. GA107 High Definition Audio Controller [alsa]
 │
 ├─ Sinks:
 │  *   54. Built-in Audio Analog Stereo        [vol: 0.45]
 │      60. HDMI / DisplayPort 1 Output         [vol: 1.00 MUTED]
 │
 ├─ Sources:
 │  *   55. Built-in Audio Analog Stereo        [vol: 0.26]
 │
 ├─ Filters:
 │
 └─ Streams:
        75. Firefox
             76. output_FL       > Built-in Audio:playback_FL	[active]

Video
 ├─ Sinks:
 │  *   63. USB2.0 HD UVC WebCam (V4L2)
"""


# ---------------------------------------------------------------------------
# audio
# ---------------------------------------------------------------------------

def test_wpctl_status_parse():
    d = audio.parse_wpctl_status(WPCTL_STATUS)
    assert [(x.id, x.default, x.volume) for x in d["sink"]] == [("54", True, 45), ("60", False, 100)]
    assert d["sink"][1].name == "HDMI / DisplayPort 1 Output"
    assert [x.id for x in d["source"]] == ["55"]
    assert [x.name for x in d["stream"]] == ["Firefox"]


def test_get_set_volume_wpctl(fake):
    fake.table["wpctl get-volume"] = "Volume: 0.40 [MUTED]\n"
    assert audio.get_volume() == (40, True)
    assert audio.set_volume(70) == 70
    assert ["wpctl", "set-volume", "-l", "1.00", "@DEFAULT_AUDIO_SINK@", "0.70"] in fake.calls


def test_volume_clamped_and_undo(fake):
    fake.table["wpctl get-volume"] = "Volume: 0.30\n"
    assert audio.set_volume(500) == 100
    from incanta.safety import undo

    entry = undo.list_entries()[0]
    assert entry["kind"] == "volume" and entry["data"]["previous"] == 30
    undo.undo_last()
    assert fake.calls[-1][-1] == "0.30"


def test_change_volume_unmutes_on_raise(fake):
    fake.table["wpctl get-volume"] = "Volume: 0.50 [MUTED]\n"
    audio.change_volume(10)
    assert ["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0"] in fake.calls


def test_pactl_fallback(fake, monkeypatch):
    monkeypatch.setattr(_util, "which", lambda n: None if n == "wpctl" else f"/usr/bin/{n}")
    fake.table["pactl get-sink-volume"] = "Volume: front-left: 32768 /  50% / -18 dB"
    fake.table["pactl get-sink-mute"] = "Mute: no"
    assert audio.get_volume() == (50, False)
    audio.set_mute(True)
    assert ["pactl", "set-sink-mute", "@DEFAULT_SINK@", "1"] in fake.calls


def test_app_volume(fake):
    fake.table["pactl -f json list sink-inputs"] = (
        '[{"index": 7, "mute": false, "properties": {"application.name": "Spotify",'
        ' "application.process.binary": "spotify"}, "volume": {"front-left": {"value_percent": "80%"}}}]')
    name, v = audio.set_app_volume("spotfy", percent=30)
    assert name == "Spotify" and v == 30
    assert ["pactl", "set-sink-input-volume", "7", "30%"] in fake.calls
    with pytest.raises(CommandError):
        audio.set_app_volume("discord", percent=10)


def test_set_default_device(fake):
    fake.table["wpctl status"] = WPCTL_STATUS
    d = audio.set_default_device("hdmi")
    assert d.id == "60" and ["wpctl", "set-default", "60"] in fake.calls


# ---------------------------------------------------------------------------
# media
# ---------------------------------------------------------------------------

def test_active_player_prefers_playing(fake):
    fake.table["playerctl -l"] = "firefox.instance1\nspotify\n"
    fake.table["playerctl -p firefox.instance1 status"] = "Paused\n"
    fake.table["playerctl -p spotify status"] = "Playing\n"
    assert media.active_player().name == "spotify"
    assert media.control("next") == "spotify"
    assert ["playerctl", "-p", "spotify", "next"] in fake.calls


def test_no_players(fake):
    fake.table["playerctl -l"] = (1, "", "No players found")
    with pytest.raises(CommandError, match="Nothing is playing"):
        media.control("play")


def test_now_playing_and_seek(fake):
    fake.table["playerctl -l"] = "spotify\n"
    fake.table["playerctl -p spotify status"] = "Playing"
    fake.table["playerctl -p spotify metadata"] = "Playing\tDaft Punk\tOne More Time\tDiscovery\t1:02\t5:20\n"
    np = media.now_playing()
    assert np["title"] == "One More Time" and np["artist"] == "Daft Punk" and np["player"] == "spotify"
    media.seek(-10)
    assert ["playerctl", "-p", "spotify", "position", "10-"] in fake.calls


def test_bad_media_action(fake):
    with pytest.raises(CommandError):
        media.control("explode")


# ---------------------------------------------------------------------------
# network
# ---------------------------------------------------------------------------

def test_split_terse():
    assert network.split_terse(r"yes:My\:Net :73:WPA2") == ["yes", "My:Net ", "73", "WPA2"]


def test_network_status_and_list(fake):
    fake.table["nmcli -t -f DEVICE,TYPE,STATE,CONNECTION device"] = (
        "wlan0:wifi:connected:Home \nlo:loopback:connected (externally):lo\nenp1:ethernet:unavailable:\n")
    fake.table["nmcli -t -f WIFI radio"] = "enabled\n"
    fake.table["nmcli -t networking connectivity"] = "full\n"
    fake.table["nmcli -t -f IN-USE,SSID,SIGNAL,SECURITY device wifi list"] = (
        "*:Home :70:WPA3\n :Cafe:40:\n :Cafe:55:\n :Home :30:WPA3\n")
    st = network.status()
    assert st["wifi"] == "Home" and st["signal"] == 70 and st["connectivity"] == "full"
    nets = network.list_networks()
    assert [(n.ssid, n.signal) for n in nets] == [("Home ", 70), ("Cafe", 55)]
    assert nets[1].security == "open"


def test_connect_saved_wifi(fake):
    fake.table["nmcli -t -f NAME,TYPE,ACTIVE connection show"] = "Home :802-11-wireless:no\n"
    fake.table["nmcli -t -f IN-USE,SSID,SIGNAL,SECURITY device wifi list"] = " :Home :70:WPA3\n"
    ssid, saved = network.resolve_wifi("home")
    assert ssid == "Home " and saved
    network.connect_wifi(ssid, None, saved)
    assert ["nmcli", "connection", "up", "id", "Home "] in fake.calls


def test_unknown_wifi(fake):
    fake.table["nmcli -t -f NAME,TYPE,ACTIVE connection show"] = ""
    fake.table["nmcli -t -f IN-USE,SSID,SIGNAL,SECURITY device wifi list"] = " :Cafe:70:\n"
    with pytest.raises(CommandError, match="Nearby: Cafe"):
        network.resolve_wifi("airport lounge")


# ---------------------------------------------------------------------------
# bluetooth
# ---------------------------------------------------------------------------

def test_bluetooth_connect_fuzzy(fake):
    fake.table["bluetoothctl devices Paired"] = ("Device A3:B8:0C:91:F4:77 ZEB-VITA 201\n"
                                                 "Device 98:47:44:B4:06:F5 realme Buds Wireless 3\n")
    fake.table["bluetoothctl devices Connected"] = ""
    fake.table["bluetoothctl info"] = "Connected: no"
    fake.table["bluetoothctl show"] = "Powered: yes"
    fake.table["bluetoothctl connect"] = "Attempting to connect\nConnection successful"
    d = bluetooth.connect("buds")
    assert d.name == "realme Buds Wireless 3"
    assert ["bluetoothctl", "connect", "98:47:44:B4:06:F5"] in fake.calls


def test_bluetooth_connect_failure(fake):
    fake.table["bluetoothctl devices Paired"] = "Device 98:47:44:B4:06:F5 Buds\n"
    fake.table["bluetoothctl info"] = "Connected: no"
    fake.table["bluetoothctl show"] = "Powered: yes"
    fake.table["bluetoothctl connect"] = "Failed to connect: org.bluez.Error.Failed"
    with pytest.raises(CommandError, match="Couldn't connect"):
        bluetooth.connect("buds")


# ---------------------------------------------------------------------------
# display
# ---------------------------------------------------------------------------

def test_brightness(fake):
    fake.table["brightnessctl -m -c backlight info"] = "intel_backlight,backlight,48000,50%,96000\n"
    fake.table["brightnessctl -m -d intel_backlight info"] = "intel_backlight,backlight,48000,50%,96000\n"
    assert display.get_brightness() == 50
    assert display.set_brightness(0) == 5  # floor: never black
    assert ["brightnessctl", "-q", "-d", "intel_backlight", "set", "5%"] in fake.calls


def test_brightness_ddcutil_fallback(fake):
    fake.table["brightnessctl -m -c backlight info"] = (1, "")
    fake.table["ddcutil getvcp 10 --brief"] = "VCP 10 C 30 100\n"
    assert display.get_brightness() == 30
    display.set_brightness(60, record=False)
    assert ["ddcutil", "setvcp", "10", "60"] in fake.calls


def test_night_light_hyprsunset_spawn(fake, monkeypatch):
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "x")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "Hyprland")
    fake.table["pgrep -x hyprsunset"] = (1, "")
    assert display.night_light(True, 3500) == "hyprsunset"
    assert ["SPAWN", "hyprsunset", "-t", "3500"] in fake.calls


def test_dnd_swaync(fake):
    fake.table["pgrep -x swaync"] = "123"
    fake.table["swaync-client -D -sw"] = "true\n"
    assert display.do_not_disturb(True) == (True, "swaync")
    assert ["swaync-client", "--dnd-on", "-sw"] in fake.calls


def test_dnd_unsupported(fake, monkeypatch):
    monkeypatch.setattr(_util, "which", lambda n: None)
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "Hyprland")
    with pytest.raises(CommandError):
        display.do_not_disturb()


# ---------------------------------------------------------------------------
# power
# ---------------------------------------------------------------------------

UPOWER = """  native-path:          BAT1
  battery
    state:               discharging
    time to empty:       2.5 hours
    percentage:          64%
    capacity:            74.1498%
    energy-rate:         12.5 W
"""


def test_battery_upower(fake):
    fake.table["upower -e"] = "/org/freedesktop/UPower/devices/battery_BAT1\n/org/freedesktop/UPower/devices/DisplayDevice\n"
    fake.table["upower -i"] = UPOWER
    b = power.battery()
    assert b["percent"] == 64 and b["state"] == "discharging" and b["health"] == 74
    assert power.describe_battery(b) == "Battery is at 64%, on battery, about 2.5 hours left."


def test_no_battery(fake, monkeypatch, tmp_path):
    fake.table["upower -e"] = "/org/freedesktop/UPower/devices/DisplayDevice\n"
    monkeypatch.setattr(power, "SYS_POWER", tmp_path / "none")
    assert power.battery() is None
    assert "no battery" in power.describe_battery(None)


def test_power_profile(fake):
    fake.table["powerprofilesctl get"] = "balanced\n"
    fake.table["powerprofilesctl list"] = "  performance:\n    Driver: x\n\n* balanced:\n\n  power-saver:\n"
    assert power.set_profile("battery") == "power-saver"
    with pytest.raises(CommandError):
        power.set_profile("turbo-ludicrous")


def test_power_action_delay(fake):
    assert "scheduled" in power.power_action("shutdown", 10)
    assert ["shutdown", "-P", "+10"] in fake.calls
    power.power_action("suspend")
    assert ["systemctl", "suspend"] in fake.calls


# ---------------------------------------------------------------------------
# packages
# ---------------------------------------------------------------------------

PACMAN_SS = """extra/htop 3.3.0-3 [installed]
    Interactive process viewer
aur/htop-git 3.3.0.r10-1 (+12 0.01)
    Interactive process viewer (git)
"""


def test_pacman_search_parse():
    pk = packages.parse_pacman_search(PACMAN_SS)
    assert [(p.name, p.source, p.installed) for p in pk] == [("htop", "extra", True), ("htop-git", "aur", False)]
    assert pk[0].description == "Interactive process viewer"


def test_install_commands(fake, monkeypatch):
    monkeypatch.setattr(_util, "which", lambda n: f"/usr/bin/{n}" if n in {"pacman", "paru", "flatpak"} else None)
    assert packages.native() == "pacman" and packages.aur_helper() == "paru"
    assert packages.install_command(["htop"], "repo") == "sudo pacman -S --needed --noconfirm htop"
    assert packages.install_command(["foo"], "aur") == "paru -S --needed --noconfirm --sudoflags -A foo"
    assert packages.install_command(["org.gimp.GIMP"], "flatpak").startswith("flatpak install -y")
    assert packages.remove_command(["htop"]) == "sudo pacman -Rs --noconfirm htop"
    with pytest.raises(CommandError, match="core system package"):
        packages.remove_command(["glibc"])


def test_source_of(fake, monkeypatch):
    monkeypatch.setattr(_util, "which", lambda n: f"/usr/bin/{n}" if n in {"pacman", "yay"} else None)
    fake.table["pacman -Si htop"] = "Name : htop"
    fake.table["pacman -Si spotify"] = (1, "", "error: package not found")
    fake.table["yay -Si --aur spotify"] = "Name : spotify"
    assert packages.source_of("htop") == "repo"
    assert packages.source_of("spotify") == "aur"


def test_pending_updates(fake, monkeypatch):
    monkeypatch.setattr(_util, "which", lambda n: f"/usr/bin/{n}" if n in {"pacman", "checkupdates", "paru"} else None)
    fake.table["checkupdates"] = "linux 6.1 -> 6.2\nmesa 1 -> 2\n"
    fake.table["paru -Qua"] = "spotify 1 -> 2\n"
    assert packages.pending_updates() == {"repo": ["linux", "mesa"], "aur": ["spotify"]}
    assert packages.update_command() == "paru -Syu --noconfirm --sudoflags -A"


def test_apt_install_and_status(fake, monkeypatch):
    monkeypatch.setattr(_util, "which", lambda n: f"/usr/bin/{n}" if n in {"apt-get", "apt-cache", "dpkg-query"} else None)
    fake.table["dpkg-query"] = "install ok installed"
    assert packages.native() == "apt" and packages.is_installed("vim")
    assert packages.install_command(["vim"], "apt") == "sudo apt-get install -y vim"


# ---------------------------------------------------------------------------
# processes
# ---------------------------------------------------------------------------

def _proc(pid, name, uid=1000, cmd=None):
    p = SimpleNamespace(pid=pid, info={"name": name, "uids": SimpleNamespace(real=uid), "cmdline": cmd or [name],
                                       "exe": f"/usr/bin/{name}"})
    return p


def test_plan_kill_refuses_session(monkeypatch):
    monkeypatch.setattr(processes, "find", lambda n: [_proc(10, "Hyprland")])
    with pytest.raises(CommandError, match="won't kill"):
        processes.plan_kill("hyprland")


def test_plan_kill_lists_pids(monkeypatch):
    monkeypatch.setattr(processes, "find", lambda n: [_proc(30, "chrome"), _proc(12, "chrome")])
    assert processes.plan_kill("chrome") == ("chrome", [12, 30])


def test_find_matches_own_processes(monkeypatch):
    import os

    import psutil

    procs = [_proc(100, "firefox"), _proc(101, "firefox", cmd=["firefox", "-contentproc"]), _proc(102, "spotify"),
             _proc(103, "firefox", uid=0)]
    monkeypatch.setattr(psutil, "process_iter", lambda attrs=None: iter(procs))
    monkeypatch.setattr(os, "getuid", lambda: 1000)
    assert [p.pid for p in processes.find("firefox")] == [100, 101]
    assert [p.pid for p in processes.find("spotfy")] == [102]


# ---------------------------------------------------------------------------
# notifications
# ---------------------------------------------------------------------------

def test_notify(fake):
    notifications.notify("Build done", "all green", urgency="low")
    assert fake.calls[-1] == ["notify-send", "-a", "Incanta", "-u", "low", "--", "Build done", "all green"]


# ---------------------------------------------------------------------------
# files
# ---------------------------------------------------------------------------

def test_parse_when():
    now = dt.datetime(2026, 12, 20, 15, 0)
    a, b = F.parse_when("yesterday", now)
    assert a == dt.datetime(2026, 12, 19) and b == dt.datetime(2026, 12, 20)
    assert F.parse_when("3 days", now)[0] == now - dt.timedelta(days=3)
    assert F.parse_when("2 hours", now)[0] == now - dt.timedelta(hours=2)
    assert F.parse_when("an hour", now)[0] == now - dt.timedelta(hours=1)
    assert F.parse_when("this week", now)[0] == now - dt.timedelta(days=7)
    assert F.parse_when(None) == (None, None)
    with pytest.raises(CommandError):
        F.parse_when("whenever")


def test_split_query():
    assert F._split_query("the tax invoice pdf", None) == (["tax", "invoice"], ["pdf"])
    words, exts = F._split_query("holiday photos", None)
    assert words == ["holiday"] and "jpg" in exts


def test_user_path_xdg(home):
    (home / ".config").mkdir()
    (home / ".config/user-dirs.dirs").write_text('XDG_DOWNLOAD_DIR="$HOME/Dl"\n')
    assert F.user_path("downloads/x.pdf") == home / "Dl/x.pdf"
    assert F.user_path("~/a") == home / "a"
    assert F.user_path("notes.txt") == home / "notes.txt"


@pytest.mark.skipif(not __import__("shutil").which("fd"), reason="fd not installed")
def test_find_files_real_fd(home):
    import os
    import time

    dl = home / "Downloads"
    dl.mkdir()
    (dl / "Tax_Invoice_2026.pdf").write_text("x")
    old = dl / "old_invoice.pdf"
    old.write_text("x")
    t = time.time() - 10 * 86400
    os.utime(old, (t, t))
    (dl / "notes.txt").write_text("x")
    hits = F.find_files("tax invoice", kind="pdf")
    assert hits[0]["name"] == "Tax_Invoice_2026.pdf"
    hits = F.find_files("invoice", modified="3 days")
    assert [h["name"] for h in hits] == ["Tax_Invoice_2026.pdf"]
    assert F.find_files("invoise")[0]["name"].endswith(".pdf")  # typo tolerant


def test_file_ops_with_undo(home):
    from incanta.safety import undo

    a = home / "a.txt"
    F.write_text(a, "one")
    F.write_text(a, "two")
    assert a.read_text() == "two"
    undo.undo_last()
    assert a.read_text() == "one"
    d = home / "dest"
    assert F.make_dir(d)
    F.move([a], d)
    assert (d / "a.txt").exists()
    undo.undo_last()
    assert a.exists() and not (d / "a.txt").exists()
    new = F.rename(a, "b")
    assert new.endswith("b.txt")
    undo.undo_last()
    assert a.exists()
    F.copy([a], d)
    undo.undo_last()
    assert not (d / "a.txt").exists() and a.exists()
    F.delete([a])
    assert not a.exists()
    undo.undo_last()
    assert a.exists()


def test_move_refuses_overwrite(home):
    (home / "a").write_text("1")
    (home / "b").write_text("2")
    with pytest.raises(CommandError, match="already exists"):
        F.move([home / "a"], home / "b")


def test_guards(home):
    with pytest.raises(CommandError):
        F.check_writable(home, "delete")
    with pytest.raises(CommandError):
        F.check_writable(F.Path("/etc/hosts"), "write")
    with pytest.raises(CommandError):
        F.delete([F.Path("/usr/bin/ls")], permanent=True)


def test_sensitive(home):
    assert F.is_sensitive(home / ".ssh/id_ed25519")
    assert F.is_sensitive(home / "project/.env")
    assert not F.is_sensitive(home / "notes.txt")


def test_read_text_truncates_and_rejects_binary(home):
    big = home / "big.log"
    big.write_text("\n".join(f"line {i}" for i in range(5000)))
    text, trunc = F.read_text(big, 1000)
    assert trunc and text.startswith("line 0") and "line 4999" in text and "omitted" in text
    binf = home / "x.bin"
    binf.write_bytes(b"\x00\x01\x02" * 100)
    with pytest.raises(CommandError, match="binary"):
        F.read_text(binf)


def test_archive_and_extract(home):
    src = home / "proj"
    (src / "sub").mkdir(parents=True)
    (src / "sub/f.txt").write_text("hello")
    for fmt in ("zip", "tar.gz"):
        out = F.archive([src], home / f"out-{fmt.replace('.', '')}", fmt)
        dest = F.extract(F.Path(out))
        found = list(F.Path(dest).rglob("f.txt"))
        assert found and found[0].read_text() == "hello"


def test_zip_slip_rejected(home):
    import zipfile

    z = home / "evil.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("../../evil.txt", "x")
    with pytest.raises(CommandError, match="unsafe"):
        F.extract(z)
