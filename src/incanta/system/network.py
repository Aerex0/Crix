"""Networking via NetworkManager (nmcli)."""

from __future__ import annotations

import re
import time
import urllib.request
from dataclasses import dataclass
from typing import Any

from incanta.system import _util
from incanta.system._util import CommandError


def split_terse(line: str) -> list[str]:
    """Split an `nmcli -t` line: ':' separates fields, '\\:' is a literal colon."""
    parts = re.split(r"(?<!\\):", line)
    return [p.replace("\\:", ":").replace("\\\\", "\\") for p in parts]


def _nm(*args: str, timeout: float = 15) -> str:
    _util.need("nmcli")
    return _util.check(["nmcli", *args], timeout=timeout)


@dataclass
class Wifi:
    ssid: str
    signal: int
    security: str
    in_use: bool


def status() -> dict[str, Any]:
    devices = []
    for line in _nm("-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device").splitlines():
        f = split_terse(line)
        if len(f) >= 4 and f[1] not in {"loopback", "bridge", "wifi-p2p", "tun"}:
            devices.append({"device": f[0], "type": f[1], "state": f[2], "connection": f[3].strip()})
    radio = _util.run(["nmcli", "-t", "-f", "WIFI", "radio"]).out.strip()
    conn = _util.run(["nmcli", "-t", "networking", "connectivity"]).out.strip()
    wifi = next((d for d in devices if d["type"] == "wifi" and d["state"] == "connected"), None)
    signal = None
    if wifi:
        for w in list_networks(rescan=False):
            if w.in_use:
                signal = w.signal
    return {"devices": devices, "wifi_radio": radio == "enabled", "connectivity": conn or "unknown",
            "wifi": wifi["connection"] if wifi else None, "signal": signal,
            "ethernet": any(d["type"] == "ethernet" and d["state"] == "connected" for d in devices)}


def set_wifi(on: bool) -> None:
    _nm("radio", "wifi", "on" if on else "off")


def list_networks(rescan: bool | None = None) -> list[Wifi]:
    """Visible networks. rescan: True = force a scan (~5 s), None = scan if stale, False = cached only."""
    mode = {True: "yes", None: "auto", False: "no"}[rescan]
    out = _nm("-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY", "device", "wifi", "list", "--rescan", mode, timeout=25)
    best: dict[str, Wifi] = {}
    for line in out.splitlines():
        f = split_terse(line)
        if len(f) < 4 or not f[1]:
            continue
        w = Wifi(f[1], int(f[2] or 0), f[3] or "open", f[0].strip() == "*")
        cur = best.get(w.ssid)
        if cur is None or w.in_use or (w.signal > cur.signal and not cur.in_use):
            best[w.ssid] = w
    return sorted(best.values(), key=lambda w: (not w.in_use, -w.signal))


def saved_connections(types: set[str] | None = None) -> list[dict[str, str]]:
    out = []
    for line in _nm("-t", "-f", "NAME,TYPE,ACTIVE", "connection", "show").splitlines():
        f = split_terse(line)
        if len(f) >= 3 and (types is None or f[1] in types):
            out.append({"name": f[0], "type": f[1], "active": f[2] == "yes"})
    return out


def resolve_wifi(name: str) -> tuple[str, bool]:
    """Find an SSID by fuzzy name. Returns (ssid, is_saved)."""
    saved = [c["name"] for c in saved_connections({"802-11-wireless"})]
    visible = [w.ssid for w in list_networks()]
    hit = _util.best_match(name, visible, key=lambda s: s.strip(), cutoff=65)
    if hit:
        return hit, hit in saved
    hit = _util.best_match(name, saved, key=lambda s: s.strip(), cutoff=65)
    if hit:
        return hit, True
    raise CommandError(f"I can't see a network called '{name}'. Nearby: "
                       + (", ".join(s.strip() for s in visible[:6]) or "none") + ".")


def connect_wifi(ssid: str, password: str | None = None, saved: bool = False) -> str:
    if saved and not password:
        _nm("connection", "up", "id", ssid, timeout=45)
    else:
        args = ["device", "wifi", "connect", ssid]
        if password:
            args += ["password", password]
        _nm(*args, timeout=45)
    return ssid.strip()


def disconnect_wifi() -> str:
    st = status()
    dev = next((d for d in st["devices"] if d["type"] == "wifi" and d["state"] == "connected"), None)
    if dev is None:
        raise CommandError("Wi-Fi isn't connected.")
    _nm("device", "disconnect", dev["device"])
    return dev["connection"]


VPN_TYPES = {"vpn", "wireguard"}


def list_vpns() -> list[dict[str, Any]]:
    vpns = saved_connections(VPN_TYPES)
    if _util.which("tailscale"):
        st = _util.run(["tailscale", "status", "--peers=false"], timeout=5)
        vpns.append({"name": "tailscale", "type": "tailscale", "active": st.ok and "stopped" not in st.out.lower()})
    return vpns


def set_vpn(name: str, on: bool) -> str:
    vpns = list_vpns()
    hit = _util.best_match(name, vpns, key=lambda v: v["name"], cutoff=55) if name else (vpns[0] if len(vpns) == 1 else None)
    if hit is None:
        raise CommandError(f"No VPN matches '{name}'. Configured: {', '.join(v['name'] for v in vpns) or 'none'}.")
    if hit["type"] == "tailscale":
        _util.check(["tailscale", "up" if on else "down"], timeout=30)
    else:
        _nm("connection", "up" if on else "down", "id", hit["name"], timeout=45)
    return hit["name"]


def ip_info(public: bool = False) -> dict[str, Any]:
    import psutil

    addrs: dict[str, list[str]] = {}
    for ifname, lst in psutil.net_if_addrs().items():
        if ifname == "lo" or ifname.startswith(("virbr", "docker", "veth", "br-")):
            continue
        ips = [a.address for a in lst if a.family.name in {"AF_INET", "AF_INET6"} and not a.address.startswith("fe80")]
        if ips:
            addrs[ifname] = ips
    gw = None
    r = _util.run(["ip", "route", "show", "default"])
    m = re.search(r"default via (\S+) dev (\S+)", r.out)
    if m:
        gw = {"gateway": m.group(1), "device": m.group(2)}
    info: dict[str, Any] = {"interfaces": addrs, "default_route": gw}
    if public:
        url = str(_util.cfg("network.public_ip_url", "https://api.ipify.org"))
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                info["public_ip"] = resp.read(64).decode().strip()
        except Exception as e:  # noqa: BLE001
            info["public_ip_error"] = str(e)
    return info


def speedtest(megabytes: int = 10) -> dict[str, float]:
    """Rough download speed + latency using a single HTTP download."""
    base = str(_util.cfg("network.speedtest_url", "https://speed.cloudflare.com/__down?bytes="))
    t0 = time.monotonic()
    with urllib.request.urlopen(base + "0", timeout=8) as r:
        r.read()
    latency = (time.monotonic() - t0) * 1000
    size = max(1, int(megabytes)) * 1_000_000
    t0 = time.monotonic()
    got = 0
    with urllib.request.urlopen(base + str(size), timeout=30) as r:
        while True:
            chunk = r.read(65536)
            if not chunk:
                break
            got += len(chunk)
            if time.monotonic() - t0 > 25:
                break
    secs = max(time.monotonic() - t0, 1e-3)
    return {"mbps": round(got * 8 / secs / 1e6, 1), "latency_ms": round(latency), "bytes": got, "seconds": round(secs, 2)}
