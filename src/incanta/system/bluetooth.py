"""Bluetooth via bluetoothctl (BlueZ)."""

from __future__ import annotations

import re
from dataclasses import dataclass

from incanta.system import _util
from incanta.system._util import CommandError


@dataclass
class BtDevice:
    mac: str
    name: str
    connected: bool = False


def _bt(*args: str, timeout: float = 10) -> str:
    _util.need("bluetoothctl")
    p = _util.run(["bluetoothctl", *args], timeout=timeout)
    if p.rc == 124:
        raise CommandError(f"bluetoothctl {args[0]} timed out")
    return p.out + p.err


def _parse_devices(text: str) -> list[BtDevice]:
    out = []
    for line in text.splitlines():
        m = re.match(r"^\s*Device\s+([0-9A-F:]{17})\s+(.*)$", line.strip(), re.I)
        if m:
            out.append(BtDevice(m.group(1), m.group(2).strip()))
    return out


def powered() -> bool:
    return bool(re.search(r"Powered:\s*yes", _bt("show")))


def set_power(on: bool) -> None:
    if on and _util.which("rfkill"):
        _util.run(["rfkill", "unblock", "bluetooth"])
    out = _bt("power", "on" if on else "off")
    if "succeeded" not in out.lower() and powered() != on:
        raise CommandError(f"Couldn't turn Bluetooth {'on' if on else 'off'}: {out.strip()[-120:]}")


def list_devices() -> list[BtDevice]:
    paired = _parse_devices(_bt("devices", "Paired"))
    if not paired:
        paired = _parse_devices(_bt("paired-devices"))
    connected = {d.mac for d in _parse_devices(_bt("devices", "Connected"))}
    if not connected and paired:
        for d in paired:
            if re.search(r"Connected:\s*yes", _bt("info", d.mac)):
                connected.add(d.mac)
    for d in paired:
        d.connected = d.mac in connected
    return paired


def _find(name: str) -> BtDevice:
    devices = list_devices()
    hit = _util.best_match(name, devices, key=lambda d: d.name, cutoff=55)
    if hit is None:
        raise CommandError(f"No paired device matches '{name}'. Paired: {', '.join(d.name for d in devices) or 'none'}.")
    return hit


def connect(name: str) -> BtDevice:
    dev = _find(name)
    if dev.connected:
        return dev
    if not powered():
        set_power(True)
    out = _bt("connect", dev.mac, timeout=25)
    if "successful" not in out.lower() and not re.search(r"Connected:\s*yes", _bt("info", dev.mac)):
        last = [ln for ln in out.splitlines() if ln.strip()][-1:] or ["unknown error"]
        raise CommandError(f"Couldn't connect to {dev.name}: {last[0].strip()}. Is it on and in range?")
    dev.connected = True
    return dev


def disconnect(name: str | None = None) -> list[str]:
    targets = [_find(name)] if name else [d for d in list_devices() if d.connected]
    for d in targets:
        _bt("disconnect", d.mac, timeout=15)
    return [d.name for d in targets]
