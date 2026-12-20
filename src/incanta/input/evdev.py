"""Listen-only evdev reader (no python-evdev needed, never grabs a device).

Used as a fallback stop key (Esc twice) and as a takeover source, and only
when ``/dev/input/event*`` is readable without root (the user is in the
``input`` group or has an ACL). It reads raw ``struct input_event`` records
from real keyboards and pointers, so it works on every desktop.

Our own input comes from virtual devices (``ydotoold virtual device``,
xdotool's XTEST, a RemoteDesktop portal's EIS device); those are skipped by
name, which is how injected events are kept out of takeover detection.
"""

from __future__ import annotations

import logging
import os
import re
import select
import struct
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from incanta.input.takeover import UserEvent

log = logging.getLogger("incanta.input.evdev")

EV_KEY, EV_REL, EV_ABS = 0x01, 0x02, 0x03
KEY_ESC = 1
BTN_MOUSE_FIRST, BTN_MOUSE_LAST = 0x110, 0x117   # BTN_LEFT .. BTN_TASK
BTN_TOUCH = 0x14A
REL_X, REL_Y, REL_HWHEEL, REL_WHEEL = 0x00, 0x01, 0x06, 0x08
REL_WHEEL_HI_RES, REL_HWHEEL_HI_RES = 0x0B, 0x0C

# struct input_event { struct timeval time; __u16 type; __u16 code; __s32 value; }
EVENT = struct.Struct("llHHi")

VIRTUAL_NAMES = re.compile(r"ydotool|xtest|virtual|uinput|eis|remote ?desktop|incanta", re.I)


@dataclass
class InputDevice:
    name: str
    path: Path
    keyboard: bool = False
    pointer: bool = False
    virtual: bool = False
    handlers: list[str] = field(default_factory=list)


def _bits(hexwords: str) -> int:
    """``B: KEY=...`` bitmaps are space-separated hex words, most significant first."""
    value = 0
    for word in hexwords.split():
        value = (value << 64) | int(word, 16)
    return value


def parse_devices(text: str, dev_dir: Path = Path("/dev/input")) -> list[InputDevice]:
    """Parse ``/proc/bus/input/devices`` into keyboards and pointers with an event node."""
    out: list[InputDevice] = []
    for block in text.strip().split("\n\n"):
        name, handlers, ev, key, rel = "", [], 0, 0, 0
        for line in block.splitlines():
            if line.startswith("N: Name="):
                name = line.split("=", 1)[1].strip().strip('"')
            elif line.startswith("H: Handlers="):
                handlers = line.split("=", 1)[1].split()
            elif line.startswith("B: EV="):
                ev = _bits(line.split("=", 1)[1])
            elif line.startswith("B: KEY="):
                key = _bits(line.split("=", 1)[1])
            elif line.startswith("B: REL="):
                rel = _bits(line.split("=", 1)[1])
        node = next((h for h in handlers if h.startswith("event")), None)
        if node is None:
            continue
        has_key = bool(ev & (1 << EV_KEY))
        keyboard = has_key and bool(key & (1 << KEY_ESC)) and "kbd" in handlers
        pointer = (bool(ev & (1 << EV_REL)) and bool(rel & (1 << REL_X))) or bool(key & (1 << BTN_TOUCH)) \
            or any(h.startswith("mouse") for h in handlers)
        if not (keyboard or pointer):
            continue
        out.append(InputDevice(name, dev_dir / node, keyboard, pointer, bool(VIRTUAL_NAMES.search(name)), handlers))
    return out


def list_devices(proc: Path = Path("/proc/bus/input/devices")) -> list[InputDevice]:
    try:
        return parse_devices(proc.read_text(errors="replace"))
    except OSError:
        return []


def readable_devices(devices: list[InputDevice] | None = None) -> list[InputDevice]:
    """Real (non-virtual) keyboards and pointers this user can open without root."""
    devs = list_devices() if devices is None else devices
    return [d for d in devs if not d.virtual and os.access(d.path, os.R_OK)]


def translate(type_: int, code: int, value: int, t: float, *, rel_x: int = 0, rel_y: int = 0) -> UserEvent | None:
    """One raw event to a :class:`UserEvent` (key releases and repeats are dropped)."""
    if type_ == EV_KEY:
        if value != 1:  # 0 release, 2 autorepeat
            return None
        if code == KEY_ESC:
            return UserEvent("esc", t)
        if BTN_MOUSE_FIRST <= code <= BTN_MOUSE_LAST or code == BTN_TOUCH:
            return UserEvent("button", t)
        return UserEvent("key", t)
    if type_ == EV_REL:
        if code in (REL_WHEEL, REL_HWHEEL, REL_WHEEL_HI_RES, REL_HWHEEL_HI_RES):
            return UserEvent("scroll", t)
        if code in (REL_X, REL_Y):
            return UserEvent("motion", t, distance=float(abs(value)))
    if type_ == EV_ABS:
        return UserEvent("motion", t, distance=1.0)
    return None


class EvdevListener:
    """Reads the given devices on a thread and calls ``on_event`` for each user event."""

    def __init__(self, devices: list[InputDevice], on_event: Callable[[UserEvent], None]) -> None:
        self.devices = devices
        self.on_event = on_event
        self._fds: dict[int, InputDevice] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def keyboards(self) -> int:
        return sum(1 for d in self.devices if d.keyboard)

    def start(self) -> int:
        """Open what can be opened; returns how many devices are being read."""
        for d in self.devices:
            try:
                fd = os.open(d.path, os.O_RDONLY | os.O_NONBLOCK)
            except OSError as exc:
                log.debug("cannot open %s (%s): %s", d.path, d.name, exc)
                continue
            self._fds[fd] = d
        if self._fds:
            self._thread = threading.Thread(target=self._run, name="incanta-evdev", daemon=True)
            self._thread.start()
        return len(self._fds)

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        try:
            while not self._stop.is_set() and self._fds:
                ready, _, _ = select.select(list(self._fds), [], [], 0.25)
                for fd in ready:
                    self._drain(fd)
        finally:
            for fd in list(self._fds):
                try:
                    os.close(fd)
                except OSError:
                    pass
            self._fds.clear()

    def _drain(self, fd: int) -> None:
        try:
            data = os.read(fd, EVENT.size * 64)
        except BlockingIOError:
            return
        except OSError:  # device unplugged
            self._fds.pop(fd, None)
            return
        now = time.monotonic()
        for off in range(0, len(data) - EVENT.size + 1, EVENT.size):
            _s, _us, type_, code, value = EVENT.unpack_from(data, off)
            ev = translate(type_, code, value, now)
            if ev is not None:
                try:
                    self.on_event(ev)
                except Exception:  # noqa: BLE001
                    log.exception("evdev handler failed")
