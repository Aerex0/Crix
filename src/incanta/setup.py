"""One-time setup: ``incanta setup hotkeys|models``.

``hotkeys`` writes Incanta's binds (hold Super+Space to talk, release to stop,
Super+Shift+Space for the text box) into a dedicated file the desktop config
sources, so removing Incanta is deleting that file and one line. Hyprland
(legacy and Lua configs), Sway and GNOME are written automatically; KDE, X11
and anything else get the lines printed, because there is no config file we
can safely extend for them.

``models`` downloads every voice model the configured engines need (Whisper,
the wake-word transcript model, Kokoro, Silero VAD) so the first spoken
request is not also a download.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger("incanta.setup")

Runner = Callable[[list[str]], str]

GNOME_SCHEMA = "org.gnome.settings-daemon.plugins.media-keys"
GNOME_KEYBINDINGS = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings"
SUPER_SPACE = "<Super>space"


def _run(argv: list[str]) -> str:
    return subprocess.run(argv, capture_output=True, text=True, timeout=15, check=True).stdout


def incanta_exe() -> str:
    return shutil.which("incanta") or "incanta"


def _config_home(override: str | Path | None = None) -> Path:
    if override:
        return Path(override).expanduser()
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


# ------------------------------------------------------------------ bind text
def hyprland_legacy_lines(exe: str) -> list[str]:
    return [
        "# Incanta hotkeys (written by `incanta setup hotkeys`)",
        f"bind  = SUPER, space, exec, {exe} ptt start",
        f"bindr = SUPER, space, exec, {exe} ptt stop",
        f"bind  = SUPER SHIFT, space, exec, {exe} overlay --open-input",
    ]


def hyprland_lua_lines(exe: str) -> list[str]:
    from incanta.desktop.hyprland import lua_str

    return [
        "-- Incanta hotkeys (written by `incanta setup hotkeys`)",
        f"hl.bind(\"SUPER + space\", hl.dsp.exec_cmd({lua_str(exe + ' ptt start')}))",
        f"hl.bind(\"SUPER + space\", hl.dsp.exec_cmd({lua_str(exe + ' ptt stop')}), {{ release = true }})",
        f"hl.bind(\"SUPER + SHIFT + space\", hl.dsp.exec_cmd({lua_str(exe + ' overlay --open-input')}))",
    ]


def sway_lines(exe: str) -> list[str]:
    return [
        "# Incanta hotkeys (written by `incanta setup hotkeys`)",
        f"bindsym $mod+space exec {exe} ptt start",
        f"bindsym --release $mod+space exec {exe} ptt stop",
        f"bindsym $mod+Shift+space exec {exe} overlay --open-input",
    ]


def manual_lines(desktop: str, exe: str) -> list[str]:
    hint = {
        "kde": "KDE Plasma: add them in System Settings > Shortcuts > Custom Shortcuts (command), "
               "or bind the commands below however your setup prefers.",
        "x11": "X11: bind the commands below with your window manager or a hotkey daemon (e.g. sxhkd).",
    }.get(desktop, "Bind these commands in your desktop's shortcut settings:")
    return [
        hint,
        f"  Super+Space (hold)    {exe} ptt start        (release: {exe} ptt stop)",
        f"  Super+Shift+Space     {exe} overlay --open-input",
    ]


# ------------------------------------------------------------------ file helpers
def _write_lines(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _append_once(path: Path, line: str) -> bool:
    text = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    if line in text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        if text and not text.endswith("\n"):
            fh.write("\n")
        fh.write(line + "\n")
    return True


def _has_incanta_bind(files: list[Path]) -> Path | None:
    for path in files:
        if path.is_file() and re.search(r"incanta\s+(ptt|overlay)", path.read_text(encoding="utf-8", errors="replace")):
            return path
    return None


def _reload(run: Runner, argv: list[str]) -> None:
    try:
        run(argv)
    except Exception as exc:  # noqa: BLE001
        log.debug("reload %s failed: %s", argv, exc)


# ------------------------------------------------------------------ desktops
def _hyprland(exe: str, cfg_home: Path, *, dry_run: bool, run: Runner, dialect: str | None) -> tuple[bool, list[str]]:
    hypr_dir = cfg_home / "hypr"
    conf, lua = hypr_dir / "hyprland.conf", hypr_dir / "hyprland.lua"
    if conf.exists():
        dialect = "legacy"
    elif lua.exists():
        dialect = "lua"
    elif dialect is None and os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        try:
            from incanta.desktop.hyprland import HyprlandAdapter

            dialect = HyprlandAdapter().dialect
        except Exception:  # noqa: BLE001
            dialect = "legacy"
    main = lua if dialect == "lua" else conf
    target = hypr_dir / ("incanta.lua" if dialect == "lua" else "incanta.conf")
    lines = hyprland_lua_lines(exe) if dialect == "lua" else hyprland_legacy_lines(exe)
    source = f'dofile("{target}")' if dialect == "lua" else f"source = {target}"

    already = _has_incanta_bind([conf, lua, *(p for p in hypr_dir.glob("*.conf") if p != target),
                                 *(p for p in hypr_dir.glob("*.lua") if p != target)])
    if already is not None:
        return True, [f"Incanta hotkeys are already bound in {already}; nothing to change."]
    if dry_run:
        return True, [f"would write {target} and add `{source}` to {main}:" , *lines]
    _write_lines(target, lines)
    _append_once(main, source)
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        _reload(run, ["hyprctl", "reload"])
    return True, [f"Wrote {target} and sourced it from {main}.",
                  "Hold Super+Space to talk; Super+Shift+Space opens the text box."]


def _sway(exe: str, cfg_home: Path, *, dry_run: bool, run: Runner) -> tuple[bool, list[str]]:
    sway_dir = cfg_home / "sway"
    main, target = sway_dir / "config", sway_dir / "incanta.conf"
    lines = sway_lines(exe)
    source = f"include {target}"
    if _has_incanta_bind([main]):
        return True, [f"Incanta hotkeys are already bound in {main}; nothing to change."]
    if dry_run:
        return True, [f"would write {target} and add `{source}` to {main}:", *lines]
    _write_lines(target, lines)
    _append_once(main, source)
    if os.environ.get("SWAYSOCK"):
        _reload(run, ["swaymsg", "reload"])
    return True, [f"Wrote {target} and included it from {main}.",
                  "Hold Super+Space to talk; Super+Shift+Space opens the text box."]


def _gnome(exe: str, *, dry_run: bool, run: Runner) -> tuple[bool, list[str]]:
    if not shutil.which("gsettings"):
        return False, ["`gsettings` not found; bind these in GNOME Settings > Keyboard > Shortcuts > Custom:", *manual_lines("gnome", exe)]
    # GNOME custom keybindings fire on press only, so talk is a toggle there.
    entries = [
        ("incanta-ptt", "Incanta push-to-talk (tap to talk, tap again to finish)", f"{exe} ptt", SUPER_SPACE),
        ("incanta-text", "Incanta text box", f"{exe} overlay --open-input", "<Super><Shift>space"),
    ]
    try:
        current = run(["gsettings", "get", GNOME_SCHEMA, "custom-keybindings"])
        paths = re.findall(r"'([^']*)'", current)
        messages: list[str] = []
        for slug, _, _, _ in entries:
            path = f"{GNOME_KEYBINDINGS}/{slug}/"
            if path not in paths:
                paths.append(path)
        if dry_run:
            return True, [f"would set GNOME custom keybindings: {entries}"]
        variant = "[" + ", ".join(f"'{p}'" for p in paths) + "]"
        run(["gsettings", "set", GNOME_SCHEMA, "custom-keybindings", variant])
        for slug, name, command, binding in entries:
            schema = f"{GNOME_SCHEMA}.custom-keybinding:{GNOME_KEYBINDINGS}/{slug}/"
            run(["gsettings", "set", schema, "name", name])
            run(["gsettings", "set", schema, "command", command])
            run(["gsettings", "set", schema, "binding", binding])
        wm = "org.gnome.desktop.wm.keybindings"
        sources = run(["gsettings", "get", wm, "switch-input-source"])
        if SUPER_SPACE in sources:
            kept = [s for s in re.findall(r"'([^']*)'", sources) if s != SUPER_SPACE]
            run(["gsettings", "set", wm, "switch-input-source", "[" + ", ".join(f"'{s}'" for s in kept) + "]"])
            messages.append(f"Removed {SUPER_SPACE} from GNOME's switch-input-source so it can talk instead of switching keyboard layout.")
        messages.append("Set GNOME hotkeys: tap Super+Space to talk (tap again to finish), Super+Shift+Space for the text box.")
        return True, messages
    except Exception as exc:  # noqa: BLE001
        return False, [f"could not set GNOME hotkeys ({exc}); bind these in Settings > Keyboard > Shortcuts > Custom:", *manual_lines("gnome", exe)]


def setup_hotkeys(
    desktop: str | None = None,
    *,
    config_home: str | Path | None = None,
    dry_run: bool = False,
    run: Runner | None = None,
    out: Callable[[str], None] = print,
    hyprland_dialect: str | None = None,
) -> int:
    """Write the hotkeys for the detected desktop. Returns 0 when binds are in place, 1 when printed for manual setup."""
    from incanta.desktop import detect_adapter_name

    name = (desktop or detect_adapter_name()).lower()
    exe = incanta_exe()
    cfg_home = _config_home(config_home)
    runner = run or _run
    if name == "hyprland":
        done, messages = _hyprland(exe, cfg_home, dry_run=dry_run, run=runner, dialect=hyprland_dialect)
    elif name == "sway":
        done, messages = _sway(exe, cfg_home, dry_run=dry_run, run=runner)
    elif name == "gnome":
        done, messages = _gnome(exe, dry_run=dry_run, run=runner)
    else:
        done, messages = False, manual_lines(name, exe)
    for message in messages:
        out(message)
    return 0 if done else 1


# ------------------------------------------------------------------ models
def _is_local_path(name: str) -> bool:
    return "/" in name or Path(name).expanduser().exists()


def _download_whisper(name: str) -> None:
    from faster_whisper.utils import download_model

    download_model(name, local_files_only=bool(os.environ.get("INCANTA_OFFLINE")))


def _stt_model_name(configured: str) -> str:
    if configured != "auto":
        return configured
    from incanta.voice.stt import _cuda_available

    return "small.en" if _cuda_available() else "base.en"


def download_models(report: Callable[[str], None] = print) -> list[str]:
    """Download every model file the configured voice engines need. Returns the labels that failed."""
    from incanta.config import get_config

    cfg = get_config()
    failures: list[str] = []

    def step(label: str, fn: Callable[[], None]) -> None:
        report(f"==> {label}")
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - one bad download must not skip the rest
            failures.append(label)
            report(f"    failed: {exc}")
        else:
            report("    ok")

    stt_name = _stt_model_name(str(cfg.get("voice.stt.model", "auto")))
    if _is_local_path(stt_name):
        report(f"==> speech recognition ({stt_name}): local file, nothing to download")
    else:
        step(f"Speech recognition model ({stt_name})", lambda: _download_whisper(stt_name))

    wake_engine = str(cfg.get("voice.wakeword.engine", "auto")).lower()
    if wake_engine != "none":
        from incanta.voice.wakeword import find_wake_model

        if find_wake_model(str(cfg.get("voice.wakeword.model", "") or "")) is None:
            wake_name = str(cfg.get("voice.wakeword.transcript_model", "tiny.en"))
            if not _is_local_path(wake_name):
                step(f"Wake-word model ({wake_name})", lambda: _download_whisper(wake_name))

    if str(cfg.get("voice.tts.engine", "auto")).lower() in ("auto", "kokoro"):
        from incanta.voice.models import ensure_file
        from incanta.voice.tts import KOKORO_BASE, KOKORO_FILES, KOKORO_VOICES

        variant = str(cfg.get("voice.tts.kokoro_model", "fp32"))

        def kokoro() -> None:
            fname, min_bytes = KOKORO_FILES.get(variant, KOKORO_FILES["fp32"])
            ensure_file(fname, KOKORO_BASE + fname, min_bytes=min_bytes)
            ensure_file(KOKORO_VOICES[0], KOKORO_BASE + KOKORO_VOICES[0], min_bytes=KOKORO_VOICES[1])

        step(f"Voice model (Kokoro {variant})", kokoro)

    if str(cfg.get("voice.vad.engine", "silero")).lower() == "silero":
        from incanta.voice.vad import ensure_silero_model

        step("Speech detection model (Silero VAD)", ensure_silero_model)

    return failures


# ------------------------------------------------------------------ CLI
USAGE = "usage: incanta setup hotkeys [--desktop NAME] [--dry-run] | incanta setup models"


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("-h", "--help"):
        print(__doc__)
        print(USAGE)
        return 0
    if not args:
        print(USAGE, file=sys.stderr)
        return 2
    if args[0] == "hotkeys":
        p = argparse.ArgumentParser(prog="incanta setup hotkeys", description="Write Incanta's Super+Space hotkeys for this desktop.")
        p.add_argument("--desktop", help="hyprland | sway | gnome | kde | x11 | generic (default: detected)")
        p.add_argument("--dry-run", action="store_true", help="print what would be written; change nothing")
        ns = p.parse_args(args[1:])
        return setup_hotkeys(ns.desktop, dry_run=ns.dry_run)
    if args[0] == "models":
        for name in ("incanta.voice.models", "incanta.voice.vad"):
            logging.getLogger(name).setLevel(logging.INFO)
        failures = download_models()
        if failures:
            print(f"could not download: {', '.join(failures)} (run `incanta setup models` again while online)", file=sys.stderr)
            return 1
        print("Voice models are ready.")
        return 0
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
