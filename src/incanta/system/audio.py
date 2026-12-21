"""Audio: PipeWire via wpctl, PulseAudio/pipewire-pulse via pactl as fallback."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from incanta.system import _util
from incanta.system._util import CommandError

SINK, SOURCE = "@DEFAULT_AUDIO_SINK@", "@DEFAULT_AUDIO_SOURCE@"


@dataclass
class Device:
    id: str
    name: str
    kind: str  # "sink" | "source"
    default: bool = False
    volume: int | None = None


def _backend() -> str:
    if _util.which("wpctl"):
        return "wpctl"
    if _util.which("pactl"):
        return "pactl"
    raise CommandError("No audio control found (need wpctl or pactl).")


def max_volume() -> int:
    return int(_util.cfg("audio.max_volume", 100))


# ---------------------------------------------------------------------------
# Master volume
# ---------------------------------------------------------------------------

def get_volume(kind: str = "sink") -> tuple[int, bool]:
    """(percent, muted) for the default output (or input with kind='source')."""
    if _backend() == "wpctl":
        out = _util.check(["wpctl", "get-volume", SINK if kind == "sink" else SOURCE])
        m = re.search(r"Volume:\s*([\d.]+)", out)
        if not m:
            raise CommandError(f"Couldn't read the volume: {out.strip()}")
        return round(float(m.group(1)) * 100), "MUTED" in out
    dev = "@DEFAULT_SINK@" if kind == "sink" else "@DEFAULT_SOURCE@"
    out = _util.check(["pactl", f"get-{kind}-volume", dev])
    m = re.search(r"(\d+)%", out)
    mute = _util.check(["pactl", f"get-{kind}-mute", dev])
    return int(m.group(1)) if m else 0, "yes" in mute.lower()


def set_volume(percent: int, kind: str = "sink", record: bool = True) -> int:
    limit = max(max_volume(), 0)
    percent = max(0, min(int(percent), limit))
    if record:
        try:
            prev, _ = get_volume(kind)
            from incanta.safety import undo

            undo.record("volume", f"volume change to {percent}%", target=kind, previous=prev)
        except Exception:  # noqa: BLE001
            pass
    if _backend() == "wpctl":
        _util.check(["wpctl", "set-volume", "-l", f"{limit / 100:.2f}", SINK if kind == "sink" else SOURCE,
                     f"{percent / 100:.2f}"])
    else:
        dev = "@DEFAULT_SINK@" if kind == "sink" else "@DEFAULT_SOURCE@"
        _util.check(["pactl", f"set-{kind}-volume", dev, f"{percent}%"])
    return percent


def change_volume(delta: int, kind: str = "sink") -> int:
    cur, muted = get_volume(kind)
    new = set_volume(cur + int(delta), kind)
    if muted and delta > 0:
        set_mute(False, kind)
    return new


def set_mute(on: bool | None = None, kind: str = "sink") -> bool:
    """on=None toggles. Returns the new muted state."""
    if _backend() == "wpctl":
        arg = "toggle" if on is None else ("1" if on else "0")
        _util.check(["wpctl", "set-mute", SINK if kind == "sink" else SOURCE, arg])
    else:
        dev = "@DEFAULT_SINK@" if kind == "sink" else "@DEFAULT_SOURCE@"
        arg = "toggle" if on is None else ("1" if on else "0")
        _util.check(["pactl", f"set-{kind}-mute", dev, arg])
    return get_volume(kind)[1]


def undo_volume(data: dict) -> str:
    v = set_volume(int(data["previous"]), data.get("target", "sink"), record=False)
    return f"Volume back to {v}%."


# ---------------------------------------------------------------------------
# Devices
# ---------------------------------------------------------------------------

_LINE = re.compile(r"^[\s│├└─]*(\*)?\s*(\d+)\.\s+(.+?)\s*(?:\[vol:\s*([\d.]+)(?:\s+MUTED)?\])?\s*$")


def parse_wpctl_status(text: str) -> dict[str, list[Device]]:
    out: dict[str, list[Device]] = {"sink": [], "source": [], "stream": []}
    section = None
    in_audio = False
    for line in text.splitlines():
        stripped = line.strip(" │├└─")
        if re.match(r"^(Audio|Video|Settings)\s*$", line.strip()):
            in_audio = line.strip() == "Audio"
            section = None
            continue
        if not in_audio:
            continue
        low = stripped.lower()
        if low.startswith("sinks:"):
            section = "sink"
            continue
        if low.startswith("sources:"):
            section = "source"
            continue
        if low.startswith("streams:"):
            section = "stream"
            continue
        if low.endswith(":"):
            section = None
            continue
        if not section:
            continue
        m = _LINE.match(line)
        if not m:
            continue
        name = m.group(3)
        if section == "stream" and (">" in name or "<" in name):
            continue  # port links under a stream
        vol = round(float(m.group(4)) * 100) if m.group(4) else None
        out[section].append(Device(m.group(2), name, section, bool(m.group(1)), vol))
    return out


def list_devices(kind: str = "sink") -> list[Device]:
    if _backend() == "wpctl":
        return parse_wpctl_status(_util.check(["wpctl", "status"]))[kind]
    data = json.loads(_util.check(["pactl", "-f", "json", "list", f"{kind}s"]))
    default = _util.check(["pactl", f"get-default-{kind}"]).strip()
    return [Device(d["name"], d.get("description") or d["name"], kind, d["name"] == default)
            for d in data if not d["name"].endswith(".monitor")]


def set_default_device(query: str, kind: str = "sink") -> Device:
    devices = list_devices(kind)
    dev = _util.best_match(query, devices, key=lambda d: d.name, cutoff=50)
    if dev is None:
        names = ", ".join(d.name for d in devices) or "none"
        raise CommandError(f"No {'output' if kind == 'sink' else 'input'} matches '{query}'. Available: {names}.")
    if _backend() == "wpctl":
        _util.check(["wpctl", "set-default", dev.id])
    else:
        _util.check(["pactl", f"set-default-{kind}", dev.id])
    return dev


# ---------------------------------------------------------------------------
# Per-application volume (pactl sink-inputs; works on PipeWire via pipewire-pulse)
# ---------------------------------------------------------------------------

@dataclass
class AppStream:
    index: str
    app: str
    binary: str
    media: str
    volume: int
    muted: bool


def list_app_streams() -> list[AppStream]:
    if not _util.which("pactl"):
        raise CommandError("Per-app volume needs pactl (pipewire-pulse or pulseaudio).")
    data = json.loads(_util.check(["pactl", "-f", "json", "list", "sink-inputs"]) or "[]")
    out = []
    for s in data:
        props = s.get("properties", {})
        vols = [int(str(c.get("value_percent", "0")).rstrip("%")) for c in (s.get("volume") or {}).values()]
        out.append(AppStream(
            str(s.get("index")),
            props.get("application.name") or props.get("node.name") or "unknown",
            props.get("application.process.binary", ""),
            props.get("media.name", ""),
            max(vols) if vols else 0,
            bool(s.get("mute")),
        ))
    return out


def _match_streams(app: str) -> list[AppStream]:
    streams = list_app_streams()
    hits = _util.rank(app, streams, key=lambda s: f"{s.app} {s.binary}", cutoff=70)
    if not hits:
        names = ", ".join(sorted({s.app for s in streams})) or "nothing is playing"
        raise CommandError(f"No app matching '{app}' is playing audio ({names}).")
    top = hits[0]
    return [s for s in hits if s.app == top.app] or [top]


def set_app_volume(app: str, percent: int | None = None, delta: int | None = None,
                   mute: bool | None = None) -> tuple[str, int]:
    streams = _match_streams(app)
    vol = streams[0].volume
    for s in streams:
        if percent is not None or delta is not None:
            new = percent if percent is not None else s.volume + int(delta or 0)
            vol = max(0, min(int(new), max_volume()))
            _util.check(["pactl", "set-sink-input-volume", s.index, f"{vol}%"])
        if mute is not None:
            _util.check(["pactl", "set-sink-input-mute", s.index, "1" if mute else "0"])
    return streams[0].app, vol
