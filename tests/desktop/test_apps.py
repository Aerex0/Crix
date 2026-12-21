""".desktop resolution with temp XDG dirs."""

from pathlib import Path

from incanta.desktop import find_apps, list_desktop_entries
from incanta.desktop.base import Window
from incanta.tools.desktop import compute_geometry, window_matches_app


def _write(d: Path, name: str, body: str) -> None:
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text("[Desktop Entry]\nType=Application\n" + body)


def _dirs(tmp_path):
    user = tmp_path / "user/applications"
    sys = tmp_path / "sys/applications"
    flat = tmp_path / "flatpak/applications"
    _write(sys, "firefox.desktop", "Name=Firefox\nGenericName=Web Browser\nExec=/usr/lib/firefox/firefox %u\nKeywords=internet;www;\n")
    _write(sys, "org.gnome.Nautilus.desktop", "Name=Files\nExec=nautilus --new-window %U\nKeywords=folder;manager;explore;\n")
    _write(sys, "htop.desktop", "Name=Htop\nExec=htop\nTerminal=true\n")
    _write(sys, "hidden-thing.desktop", "Name=Helper\nExec=helper\nNoDisplay=true\n")
    _write(sys, "masked.desktop", "Name=Masked App\nExec=masked\n")
    _write(user, "masked.desktop", "Name=Masked App\nHidden=true\n")
    _write(user, "firefox.desktop", "Name=Firefox (custom)\nGenericName=Web Browser\nExec=firefox -P work %u\nStartupWMClass=firefox\n")
    _write(flat, "com.spotify.Client.desktop", "Name=Spotify\nExec=/usr/bin/flatpak run --branch=stable --command=spotify com.spotify.Client @@u %U @@\n")
    _write(sys / "kde4", "kate.desktop", "Name=Kate\nExec=kate %F\n")
    return [user, sys, flat]


def test_entries_and_overrides(tmp_path):
    entries = {e.id: e for e in list_desktop_entries(_dirs(tmp_path))}
    assert entries["firefox"].name == "Firefox (custom)"  # user dir wins
    assert "masked" not in entries                         # Hidden=true masks
    assert "hidden-thing" not in entries                   # NoDisplay hidden from listing
    assert "kde4-kate" in entries                          # subdir id rule
    assert entries["firefox"].command() == ["firefox", "-P", "work"]
    assert entries["htop"].terminal
    assert entries["com.spotify.Client"].binary() == "client"


def test_fuzzy(tmp_path):
    pool = list_desktop_entries(_dirs(tmp_path), include_hidden=True)
    assert find_apps("firefox", pool)[0][1].id == "firefox"
    assert find_apps("files", pool)[0][1].id == "org.gnome.Nautilus"
    assert find_apps("spotify", pool)[0][1].id == "com.spotify.Client"
    assert find_apps("web browser", pool)[0][1].id == "firefox"
    assert find_apps("nautilus", pool)[0][1].id == "org.gnome.Nautilus"
    assert find_apps("zzzqqq", pool) == []


def test_window_matches_app(tmp_path):
    entries = {e.id: e for e in list_desktop_entries(_dirs(tmp_path))}
    assert window_matches_app(Window(id="1", title="x", app_id="firefox"), entries["firefox"])
    assert window_matches_app(Window(id="1", title="x", app_id="org.gnome.nautilus"), entries["org.gnome.Nautilus"])
    assert not window_matches_app(Window(id="1", title="x", app_id="foot"), entries["firefox"])


def test_geometry():
    area = (60, 10, 1850, 1060)
    assert compute_geometry("left", area) == (60, 10, 925, 1060)
    assert compute_geometry("right", area) == (985, 10, 925, 1060)
    assert compute_geometry("bottom-right", area) == (985, 540, 925, 530)
    assert compute_geometry("maximize", area, gap=5) == (65, 15, 1840, 1050)
    x, y, w, h = compute_geometry("right-third", (0, 0, 1920, 1080))
    assert (x, w) == (1280, 640)


def test_folder_named_finds_home_folders_by_spoken_name(tmp_path):
    from incanta.tools.desktop import folder_named

    (tmp_path / "Documents").mkdir()
    (tmp_path / "notes.txt").write_text("x")
    assert folder_named("documents", home=tmp_path) == tmp_path / "Documents"
    assert folder_named("Documents folder", home=tmp_path) == tmp_path / "Documents"
    assert folder_named(str(tmp_path / "Documents")) == tmp_path / "Documents"
    assert folder_named("notes.txt", home=tmp_path) is None
    assert folder_named("go back", home=tmp_path) is None
    assert folder_named("", home=tmp_path) is None


def test_the_launcher_named_after_the_binary_beats_its_helper_tools(tmp_path):
    apps = tmp_path / "applications"
    _write(apps, "thunar.desktop", "Name=Thunar File Manager\nExec=thunar %F\n")
    _write(apps, "thunar-bulk-rename.desktop", "Name=Bulk Rename\nExec=thunar --bulk-rename %F\n")
    pool = list_desktop_entries([apps], include_hidden=True)
    assert find_apps("thunar", pool)[0][1].id == "thunar"
