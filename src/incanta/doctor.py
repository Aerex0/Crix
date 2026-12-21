"""`incanta doctor`: check everything Incanta needs and say how to fix what is missing.

    incanta doctor             all checks (one cheap /models request to the LLM provider)
    incanta doctor --offline   skip network checks
    incanta doctor --fix       also print install commands for this distro
    incanta doctor --json      machine-readable output

Other subsystems are imported lazily: a module that is missing or broken is
a WARN, never a crash. API keys are reported by name only, never by value.
"""

from __future__ import annotations

import argparse
import grp
import json
import os
import platform
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

OK, WARN, FAIL, SKIP = "OK", "WARN", "FAIL", "SKIP"

# logical package -> {package manager: package name}
PACKAGES: dict[str, dict[str, str]] = {
    "ydotool": {"pacman": "ydotool", "apt": "ydotool", "dnf": "ydotool", "zypper": "ydotool"},
    "wtype": {"pacman": "wtype", "apt": "wtype", "dnf": "wtype", "zypper": "wtype"},
    "wl-clipboard": {"pacman": "wl-clipboard", "apt": "wl-clipboard", "dnf": "wl-clipboard", "zypper": "wl-clipboard"},
    "grim": {"pacman": "grim", "apt": "grim", "dnf": "grim", "zypper": "grim"},
    "slurp": {"pacman": "slurp", "apt": "slurp", "dnf": "slurp", "zypper": "slurp"},
    "playerctl": {"pacman": "playerctl", "apt": "playerctl", "dnf": "playerctl", "zypper": "playerctl"},
    "brightnessctl": {"pacman": "brightnessctl", "apt": "brightnessctl", "dnf": "brightnessctl", "zypper": "brightnessctl"},
    "libnotify": {"pacman": "libnotify", "apt": "libnotify-bin", "dnf": "libnotify", "zypper": "libnotify-tools"},
    "espeak-ng": {"pacman": "espeak-ng", "apt": "espeak-ng", "dnf": "espeak-ng", "zypper": "espeak-ng"},
    "portaudio": {"pacman": "portaudio", "apt": "libportaudio2", "dnf": "portaudio", "zypper": "portaudio"},
    "at-spi2-core": {"pacman": "at-spi2-core", "apt": "at-spi2-core", "dnf": "at-spi2-core", "zypper": "at-spi2-core"},
    "gtk-layer-shell": {"pacman": "gtk-layer-shell", "apt": "gir1.2-gtklayershell-0.1", "dnf": "gtk-layer-shell", "zypper": "typelib-1_0-GtkLayerShell-0_1"},
    "python-gobject": {"pacman": "python-gobject", "apt": "python3-gi gir1.2-gtk-3.0 gir1.2-atspi-2.0", "dnf": "python3-gobject gtk3", "zypper": "python3-gobject typelib-1_0-Gtk-3_0"},
    "wireplumber": {"pacman": "wireplumber", "apt": "wireplumber", "dnf": "wireplumber", "zypper": "wireplumber"},
    "networkmanager": {"pacman": "networkmanager", "apt": "network-manager", "dnf": "NetworkManager", "zypper": "NetworkManager"},
    "ffmpeg": {"pacman": "ffmpeg", "apt": "ffmpeg", "dnf": "ffmpeg-free", "zypper": "ffmpeg"},
    "qrencode": {"pacman": "qrencode", "apt": "qrencode", "dnf": "qrencode", "zypper": "qrencode"},
    "xdotool": {"pacman": "xdotool", "apt": "xdotool", "dnf": "xdotool", "zypper": "xdotool"},
    "scrot": {"pacman": "maim", "apt": "maim", "dnf": "maim", "zypper": "maim"},
}

INSTALL_CMD = {
    "pacman": "sudo pacman -S --needed {pkgs}",
    "apt": "sudo apt install {pkgs}",
    "dnf": "sudo dnf install {pkgs}",
    "zypper": "sudo zypper install {pkgs}",
}

API_KEY_NAMES = [
    "OPENCODE_API_KEY", "OPENROUTER_API_KEY", "GROQ_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "MISTRAL_API_KEY", "TAVILY_API_KEY",
]


@dataclass
class Check:
    name: str
    status: str
    detail: str = ""
    fix: str = ""
    packages: list[str] = field(default_factory=list)
    group: str = "system"


def which(cmd: str) -> str | None:
    return shutil.which(cmd)


def _run(cmd: list[str], timeout: float = 5) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


def detect_pkg_manager() -> str | None:
    for pm in ("pacman", "apt", "dnf", "zypper"):
        if which(pm if pm != "apt" else "apt-get"):
            return pm
    return None


def session_type() -> str:
    return os.environ.get("XDG_SESSION_TYPE") or ("wayland" if os.environ.get("WAYLAND_DISPLAY") else "x11" if os.environ.get("DISPLAY") else "tty")


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


def check_python() -> list[Check]:
    v = sys.version_info
    ok = v >= (3, 12)
    return [Check("Python", OK if ok else FAIL, f"{platform.python_version()} ({sys.executable})",
                  "" if ok else "Incanta needs Python 3.12+; `uv tool install` picks one for you.", group="core")]


def check_config() -> list[Check]:
    try:
        from incanta.config import CONFIG_DIR, get_config

        cfg = get_config()
        if cfg.path:
            return [Check("Config file", OK, str(cfg.path), group="core")]
        return [Check("Config file", WARN, f"none (defaults); expected {CONFIG_DIR / 'config.toml'}",
                      "Run install.sh or copy config.example.toml to ~/.config/incanta/config.toml", group="core")]
    except Exception as e:  # noqa: BLE001
        return [Check("Config file", FAIL, f"cannot load: {e}", "Fix the TOML syntax error shown above.", group="core")]


def check_desktop() -> list[Check]:
    st = session_type()
    desk = os.environ.get("XDG_CURRENT_DESKTOP", "") or "unknown"
    try:
        from incanta.desktop import get_desktop

        adapter = get_desktop()
        name = getattr(adapter, "name", type(adapter).__name__)
        generic = "generic" in str(name).lower()
        return [Check("Desktop", WARN if generic else OK, f"{desk} / {st} → {name}",
                      "Window control is limited on this desktop (generic adapter)." if generic else "", group="desktop")]
    except ImportError as e:
        return [Check("Desktop", WARN, f"{desk} / {st}; incanta.desktop unavailable ({e})", group="desktop")]
    except Exception as e:  # noqa: BLE001
        return [Check("Desktop", WARN, f"{desk} / {st}; adapter failed: {e}", group="desktop")]


def check_input() -> list[Check]:
    out: list[Check] = []
    st = session_type()
    runtime = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    sock = os.environ.get("YDOTOOL_SOCKET") or f"{runtime}/.ydotool_socket"
    has_ydotool = bool(which("ydotool"))
    if has_ydotool:
        if Path(sock).exists() or Path("/tmp/.ydotool_socket").exists():
            out.append(Check("ydotoold", OK, f"socket {sock if Path(sock).exists() else '/tmp/.ydotool_socket'}", group="input"))
        else:
            out.append(Check("ydotoold", WARN, "ydotool installed but the daemon socket is missing",
                             "systemctl --user enable --now ydotool.service   (or run install.sh)", group="input"))
    else:
        out.append(Check("ydotool", WARN if st == "wayland" else SKIP, "not installed (keyboard/mouse on Wayland)",
                         "Install ydotool", ["ydotool"], group="input"))
    uinput = Path("/dev/uinput")
    if uinput.exists():
        if os.access(uinput, os.W_OK):
            out.append(Check("/dev/uinput", OK, "writable", group="input"))
        else:
            out.append(Check("/dev/uinput", WARN, "not writable by you (ydotoold must run as root or you need the input group)",
                             "sudo usermod -aG input $USER and add a udev rule: KERNEL==\"uinput\", GROUP=\"input\", MODE=\"0660\"; then re-login",
                             group="input"))
    try:
        in_group = "input" in {grp.getgrgid(g).gr_name for g in os.getgroups()}
    except (KeyError, OSError):
        in_group = False
    out.append(Check("input group", OK if in_group else WARN, "member" if in_group else "not a member",
                     "" if in_group else "sudo usermod -aG input $USER  (then log out and back in)", group="input"))
    if st == "wayland" and not which("wtype"):
        out.append(Check("wtype", WARN, "not installed (fast Unicode typing on wlroots)", "Install wtype", ["wtype"], group="input"))
    if st == "x11" and not which("xdotool"):
        out.append(Check("xdotool", FAIL, "needed on X11", "Install xdotool", ["xdotool"], group="input"))
    try:
        from incanta.input import get_input

        backend = get_input()
        out.append(Check("Input backend", OK, getattr(backend, "name", type(backend).__name__), group="input"))
    except ImportError:
        pass
    except Exception as e:  # noqa: BLE001
        out.append(Check("Input backend", FAIL, str(e), "Install ydotool (Wayland) or xdotool (X11).", group="input"))
    return out


def check_tools() -> list[Check]:
    st = session_type()
    out: list[Check] = []
    shot = [c for c in ("grim", "gnome-screenshot", "spectacle", "maim", "scrot", "import") if which(c)]
    want = "grim" if st == "wayland" else "scrot"
    out.append(Check("Screenshot", OK if shot else FAIL, ", ".join(shot) or "no screenshot tool",
                     "" if shot else "Install grim (Wayland) or maim (X11)", [] if shot else [want], group="desktop"))
    if st == "wayland":
        out.append(Check("slurp", OK if which("slurp") else WARN, "region picker" if which("slurp") else "not installed",
                         "" if which("slurp") else "Install slurp", [] if which("slurp") else ["slurp"], group="desktop"))
        wl = which("wl-copy") and which("wl-paste")
        out.append(Check("Clipboard", OK if wl else WARN, "wl-clipboard" if wl else "wl-copy/wl-paste missing",
                         "" if wl else "Install wl-clipboard", [] if wl else ["wl-clipboard"], group="desktop"))
    for cmd, label, pkg, why in (
        ("wpctl", "PipeWire (wpctl)", "wireplumber", "volume control"),
        ("playerctl", "playerctl", "playerctl", "media control"),
        ("nmcli", "NetworkManager (nmcli)", "networkmanager", "wifi control"),
        ("brightnessctl", "brightnessctl", "brightnessctl", "screen brightness"),
        ("notify-send", "notify-send", "libnotify", "notifications"),
        ("ffmpeg", "ffmpeg", "ffmpeg", "phone/browser audio"),
    ):
        path = which(cmd)
        if cmd == "wpctl" and not path and which("pactl"):
            out.append(Check(label, OK, "pactl (PulseAudio) found", group="system"))
            continue
        out.append(Check(label, OK if path else WARN, why if path else f"missing: {why} unavailable",
                         "" if path else f"Install {pkg}", [] if path else [pkg], group="system"))
    if which("wpctl"):
        r = _run(["wpctl", "status"])
        if r is None or r.returncode != 0:
            out.append(Check("PipeWire running", WARN, "wpctl cannot reach PipeWire",
                             "systemctl --user enable --now pipewire wireplumber", group="system"))
    return out


def check_atspi() -> list[Check]:
    try:
        from incanta.perception import atspi
    except Exception as e:  # noqa: BLE001
        return [Check("AT-SPI", WARN, f"incanta.perception.atspi unavailable ({type(e).__name__})", group="accessibility")]
    fn: Callable[[], list[tuple[bool, str, str]]] | None = getattr(atspi, "doctor_checks", None)
    if fn is None:
        return [Check("AT-SPI", WARN, "no doctor_checks() in incanta.perception.atspi", group="accessibility")]
    try:
        rows = fn()
    except Exception as e:  # noqa: BLE001
        return [Check("AT-SPI", WARN, f"checks failed: {e}", group="accessibility")]
    out = []
    for ok, msg, fix in rows:
        pk = ["python-gobject", "at-spi2-core"] if (not ok and "python" in msg.lower()) else []
        out.append(Check("AT-SPI", OK if ok else WARN, msg, fix, pk, group="accessibility"))
    return out


def check_capture() -> list[Check]:
    """Screen frame ring: stream grant and polling fallback (never opens a dialog)."""
    try:
        from incanta.perception.capture import doctor_checks
    except Exception as e:  # noqa: BLE001
        return [Check("capture", WARN, f"incanta.perception.capture unavailable ({type(e).__name__})", group="capture")]
    return [Check("capture", OK if ok else WARN, msg, fix, group="capture") for ok, msg, fix in doctor_checks()]


def check_overlay() -> list[Check]:
    try:
        from incanta.ui.overlay import find_python
    except Exception as e:  # noqa: BLE001
        return [Check("Overlay (GTK)", WARN, f"unavailable: {e}", group="ui")]
    py = find_python()
    if not py:
        return [Check("Overlay (GTK)", WARN, "no system Python with PyGObject + GTK 3",
                      "Install python-gobject and gtk3", ["python-gobject"], group="ui")]
    r = _run([py, "-c", "import gi; gi.require_version('GtkLayerShell','0.1'); from gi.repository import GtkLayerShell"])
    if r is not None and r.returncode == 0:
        return [Check("Overlay (GTK)", OK, f"{py} with gtk-layer-shell", group="ui")]
    return [Check("Overlay (GTK)", WARN, f"{py} has GTK 3 but no gtk-layer-shell (falls back to a normal window)",
                  "Install gtk-layer-shell", ["gtk-layer-shell"], group="ui")]


def check_audio_devices() -> list[Check]:
    try:
        import sounddevice as sd  # type: ignore
    except Exception as e:  # noqa: BLE001
        pk = ["portaudio"] if "PortAudio" in str(e) else []
        fix = "Install portaudio" if pk else "uv tool install --reinstall 'incanta[voice]'  (voice extras)"
        return [Check("Microphone", WARN, f"sounddevice unavailable ({type(e).__name__}: {str(e)[:60]})", fix, pk, group="voice")]
    try:
        devs = sd.query_devices()
        mics = [d for d in devs if d.get("max_input_channels", 0) > 0]
        default = None
        try:
            default = sd.query_devices(kind="input")["name"]
        except Exception:  # noqa: BLE001
            pass
    except Exception as e:  # noqa: BLE001
        return [Check("Microphone", FAIL, f"cannot list devices: {e}", "Check PipeWire/PulseAudio is running", group="voice")]
    if not mics:
        return [Check("Microphone", FAIL, "no input devices", "Plug in a microphone or check `wpctl status`", group="voice")]
    return [Check("Microphone", OK, f"{len(mics)} input device(s); default: {default or mics[0]['name']}", group="voice")]


def _hf_cached(prefix: str) -> list[str]:
    root = Path(os.environ.get("HF_HOME", Path.home() / ".cache" / "huggingface")) / "hub"
    if not root.exists():
        return []
    return sorted(p.name.split("--")[-1] for p in root.glob(f"models--*{prefix}*"))


def check_models() -> list[Check]:
    out: list[Check] = []
    try:
        from incanta.config import get_config

        cfg = get_config()
        mdir = cfg.cache_dir / "models"
        engine = str(cfg.get("voice.stt.engine", "faster-whisper"))
        tts_engine = str(cfg.get("voice.tts.engine", "auto"))
    except Exception as e:  # noqa: BLE001
        return [Check("Voice models", WARN, f"config unavailable: {e}", group="voice")]
    if engine in ("faster-whisper", "auto"):
        whisper = _hf_cached("faster-whisper") + _hf_cached("distil-whisper")
        out.append(Check("STT model", OK if whisper else WARN, ", ".join(whisper) or "faster-whisper not downloaded yet",
                         "" if whisper else "It downloads on first use (~150-500 MB); run `incanta voice` once while online.", group="voice"))
    else:
        out.append(Check("STT model", OK, f"engine={engine} (cloud)", group="voice"))
    files = {p.name for p in mdir.glob("*")} if mdir.exists() else set()
    kokoro = sorted(f for f in files if f.startswith("kokoro") and f.endswith(".onnx"))
    if tts_engine in ("auto", "kokoro"):
        if kokoro:
            out.append(Check("TTS model", OK, f"Kokoro: {', '.join(kokoro)}", group="voice"))
        elif which("espeak-ng"):
            out.append(Check("TTS model", WARN, "Kokoro not downloaded; espeak-ng fallback available",
                             "It downloads on first use (~90 MB).", group="voice"))
        else:
            out.append(Check("TTS model", WARN, "Kokoro not downloaded and espeak-ng missing",
                             "Install espeak-ng for an instant offline voice", ["espeak-ng"], group="voice"))
    else:
        out.append(Check("TTS model", OK, f"engine={tts_engine}", group="voice"))
    out.append(Check("VAD model", OK if "silero_vad.onnx" in files else WARN,
                     "silero_vad.onnx" if "silero_vad.onnx" in files else "not downloaded yet (2 MB, on first use)", group="voice"))
    try:
        from incanta.voice.wakeword import find_wake_model

        wm = find_wake_model(str(cfg.get("voice.wakeword.model", "") or ""))
        eng = str(cfg.get("voice.wakeword.engine", "auto"))
        if wm:
            out.append(Check("Wake word", OK, f"{wm.name} ({eng})", group="voice"))
        else:
            out.append(Check("Wake word", WARN if eng == "livekit" else OK,
                             "no hey_incanta.onnx; using the transcript wake word (works, a bit slower)",
                             "Optional: train one (see WAKEWORD.md) and set voice.wakeword.model", group="voice"))
    except Exception as e:  # noqa: BLE001
        out.append(Check("Wake word", WARN, f"incanta.voice.wakeword unavailable ({type(e).__name__})", group="voice"))
    return out


def check_keys() -> list[Check]:
    try:
        from incanta.config import get_config

        get_config()  # loads .env files
    except Exception:  # noqa: BLE001
        pass
    present = [k for k in API_KEY_NAMES if os.environ.get(k)]
    if present:
        return [Check("API keys", OK, "set: " + ", ".join(present), group="llm")]
    return [Check("API keys", WARN, "none set; Incanta will use a local Ollama model",
                  "Free cloud models: add OPENROUTER_API_KEY or OPENCODE_API_KEY to ~/.config/incanta/.env", group="llm")]


def check_llm(offline: bool = False) -> list[Check]:
    try:
        from incanta.brain.llm import resolve_settings

        s = resolve_settings("main")
    except Exception as e:  # noqa: BLE001
        return [Check("LLM", FAIL, f"cannot resolve provider: {e}", "Check the [llm] section of config.toml", group="llm")]
    label = f"{s.provider} · {s.model or '(auto-pick)'}"
    out = [Check("LLM provider", OK, label, group="llm")]
    if offline:
        out.append(Check("LLM reachable", SKIP, "--offline", group="llm"))
        return out
    import urllib.error
    import urllib.request

    url = s.base_url.rstrip("/") + "/models"
    headers = {"User-Agent": "incanta-doctor"}
    if s.api_key and s.api_key != "not-needed":
        headers["Authorization"] = f"Bearer {s.api_key}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=6) as resp:
            body = json.loads(resp.read() or b"{}")
        data = body.get("data", body.get("models", [])) if isinstance(body, dict) else body
        n = len(data) if isinstance(data, list) else 0
        ids = {str(m.get("id", "")) for m in data if isinstance(m, dict)} if isinstance(data, list) else set()
        detail = f"{n} models at {url.split('/models')[0]}"
        status = OK
        fix = ""
        if s.model and s.model != "auto" and ids and s.model not in ids:
            status, fix = WARN, f"model '{s.model}' is not listed; run `incanta models` to pick one"
            detail += f"; '{s.model}' not listed"
        out.append(Check("LLM reachable", status, detail, fix, group="llm"))
    except urllib.error.HTTPError as e:
        fix = "API key rejected: check the key in ~/.config/incanta/.env" if e.code in (401, 403) else ""
        out.append(Check("LLM reachable", FAIL if e.code in (401, 403) else WARN, f"HTTP {e.code} from {url}", fix, group="llm"))
    except Exception as e:  # noqa: BLE001
        if s.provider == "ollama":
            fix = "Start Ollama (`systemctl enable --now ollama`) and `ollama pull " + (s.model or "qwen3:8b") + "`, or add a free OPENROUTER_API_KEY"
        else:
            fix = "Check your network connection"
        out.append(Check("LLM reachable", FAIL, f"{type(e).__name__}: {str(e)[:80]}", fix, group="llm"))
    return out


ALL_CHECKS: list[Callable[..., list[Check]]] = [
    check_python, check_config, check_desktop, check_input, check_tools, check_atspi, check_capture,
    check_overlay, check_audio_devices, check_models, check_keys, check_llm,
]


def run_checks(offline: bool = False) -> list[Check]:
    results: list[Check] = []
    for fn in ALL_CHECKS:
        try:
            results.extend(fn(offline) if fn is check_llm else fn())
        except Exception as e:  # noqa: BLE001 - doctor must never crash
            results.append(Check(fn.__name__.replace("check_", ""), WARN, f"check crashed: {type(e).__name__}: {e}"))
    return results


def install_commands(checks: list[Check], pm: str | None) -> list[str]:
    wanted: list[str] = []
    for c in checks:
        if c.status in (WARN, FAIL):
            for p in c.packages:
                if p not in wanted:
                    wanted.append(p)
    if not wanted:
        return []
    if pm is None:
        return ["# unknown package manager; install: " + " ".join(wanted)]
    names = " ".join(PACKAGES.get(p, {}).get(pm, p) for p in wanted)
    return [INSTALL_CMD[pm].format(pkgs=names)]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="incanta doctor", description="Check that Incanta can see, hear, speak and act on this machine.")
    ap.add_argument("--offline", action="store_true", help="skip the LLM network check")
    ap.add_argument("--fix", action="store_true", help="print install commands for missing packages")
    ap.add_argument("--json", action="store_true", help="JSON output")
    args = ap.parse_args(argv)

    checks = run_checks(offline=args.offline)
    pm = detect_pkg_manager()
    fixes = install_commands(checks, pm)
    fails = sum(c.status == FAIL for c in checks)
    warns = sum(c.status == WARN for c in checks)

    if args.json:
        print(json.dumps({"checks": [asdict(c) for c in checks], "install": fixes, "fail": fails, "warn": warns}, indent=2))
        return 1 if fails else 0

    from rich.console import Console
    from rich.table import Table

    con = Console()
    style = {OK: "bold green", WARN: "bold yellow", FAIL: "bold red", SKIP: "dim"}
    icon = {OK: "✔", WARN: "!", FAIL: "✘", SKIP: "·"}
    table = Table(title="[bold magenta]Incanta doctor[/]", title_justify="left", show_lines=False, header_style="bold dim", expand=False)
    table.add_column("", width=2)
    table.add_column("Check", style="bold")
    table.add_column("Status")
    table.add_column("Details / fix", overflow="fold")
    last_group = None
    for c in checks:
        if last_group is not None and c.group != last_group:
            table.add_section()
        last_group = c.group
        detail = c.detail
        if c.fix and c.status in (WARN, FAIL):
            detail += f"\n[cyan]FIX[/] {c.fix}"
        table.add_row(f"[{style[c.status]}]{icon[c.status]}[/]", c.name, f"[{style[c.status]}]{c.status}[/]", detail)
    con.print(table)
    summary = f"[green]{sum(c.status == OK for c in checks)} ok[/]  [yellow]{warns} warn[/]  [red]{fails} fail[/]"
    con.print(summary)
    if fixes:
        if args.fix:
            con.print(f"\n[bold]Install missing packages[/] ({pm or 'unknown distro'}):")
            for cmd in fixes:
                con.print(f"  [cyan]{cmd}[/]", highlight=False)
        else:
            con.print("[dim]Run `incanta doctor --fix` for install commands.[/]")
    if not fails:
        con.print("[bold green]Incanta is ready.[/] Try: [cyan]incanta run[/]  or  [cyan]incanta serve[/]")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
