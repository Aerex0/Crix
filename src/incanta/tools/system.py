"""System control tools: audio, media, network, bluetooth, display, power,
packages, processes, notifications, undo. Backends live in ``incanta.system``.

Tools whose real risk depends on their arguments have a LOW baseline and call
``ctx.require`` with the exact action (so the user hears precisely what will
happen, once)."""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from incanta.core.tools import Risk, ToolContext, ToolResult, tool
from incanta.system import bluetooth as bt
from incanta.system import audio, display, media, network, notifications, packages, power, processes, sysinfo
from incanta.system._util import CommandError, human_bytes


async def _t(fn: Any, *a: Any, **kw: Any) -> Any:
    return await asyncio.to_thread(fn, *a, **kw)


def _ok(text: str, data: Any = None) -> ToolResult:
    return ToolResult(ok=True, output=text, data=data)


def _err(e: Exception) -> ToolResult:
    return ToolResult(ok=False, output=str(e))


# ---------------------------------------------------------------------------
# Audio
# ---------------------------------------------------------------------------

def _friendly(fn):
    """Turn expected, user-facing failures (CommandError) into a clean spoken result."""
    import functools

    @functools.wraps(fn)
    async def wrapper(*a, **kw):
        try:
            return await fn(*a, **kw)
        except CommandError as e:
            return ToolResult(ok=False, output=str(e))

    return wrapper


@tool(risk=Risk.SAFE, category="audio")
@_friendly
async def get_volume() -> ToolResult:
    """Get the current output volume and mute state."""
    v, muted = await _t(audio.get_volume)
    return _ok(f"Volume is {v}%" + (", muted." if muted else "."), {"percent": v, "muted": muted})


@tool(risk=Risk.LOW, category="audio")
@_friendly
async def set_volume(percent: int, app: str | None = None) -> ToolResult:
    """Set the output volume.

    Args:
        percent: 0-100 (above 100 only if audio.max_volume allows it).
        app: Only change this application's volume, e.g. "spotify".
    """
    if app:
        name, v = await _t(audio.set_app_volume, app, percent=percent)
        return _ok(f"{name} volume set to {v}%.", {"app": name, "percent": v})
    v = await _t(audio.set_volume, percent)
    return _ok(f"Volume set to {v}%.", {"percent": v})


@tool(risk=Risk.LOW, category="audio")
@_friendly
async def change_volume(delta: int, app: str | None = None) -> ToolResult:
    """Raise or lower the volume by a relative amount.

    Args:
        delta: Percentage points, e.g. 10 or -10.
        app: Only change this application's volume.
    """
    if app:
        name, v = await _t(audio.set_app_volume, app, delta=delta)
        return _ok(f"{name} volume is now {v}%.", {"app": name, "percent": v})
    v = await _t(audio.change_volume, delta)
    return _ok(f"Volume {v}%.", {"percent": v})


@tool(risk=Risk.LOW, category="audio")
@_friendly
async def mute(on: bool | None = None, microphone: bool = False, app: str | None = None) -> ToolResult:
    """Mute or unmute the speakers or microphone. Omit `on` to toggle.

    Args:
        on: true to mute, false to unmute, omit to toggle.
        microphone: Mute the microphone instead of the speakers.
        app: Mute only this application (needs on=true/false).
    """
    if app:
        name, _ = await _t(audio.set_app_volume, app, mute=True if on is None else on)
        return _ok(f"{name} {'muted' if on in (None, True) else 'unmuted'}.")
    kind = "source" if microphone else "sink"
    state = await _t(audio.set_mute, on, kind)
    what = "Microphone" if microphone else "Sound"
    return _ok(f"{what} {'muted' if state else 'unmuted'}.", {"muted": state})


@tool(risk=Risk.SAFE, category="audio")
@_friendly
async def list_audio_devices(kind: Literal["output", "input", "apps"] = "output") -> ToolResult:
    """List speakers/headphones (output), microphones (input), or apps playing audio."""
    if kind == "apps":
        streams = await _t(audio.list_app_streams)
        if not streams:
            return _ok("No apps are playing audio.", [])
        txt = ", ".join(f"{s.app} at {s.volume}%{' (muted)' if s.muted else ''}" for s in streams)
        return _ok(f"Playing audio: {txt}.", [s.__dict__ for s in streams])
    devs = await _t(audio.list_devices, "sink" if kind == "output" else "source")
    if not devs:
        return _ok(f"No audio {kind} devices found.", [])
    txt = "; ".join(f"{d.name}{' (current)' if d.default else ''}" for d in devs)
    return _ok(f"{kind.title()} devices: {txt}.", [d.__dict__ for d in devs])


@tool(risk=Risk.LOW, category="audio")
@_friendly
async def set_audio_device(name: str, kind: Literal["output", "input"] = "output") -> ToolResult:
    """Switch the default speaker/headphones or microphone by name, e.g. "headphones", "HDMI".

    Args:
        name: Part of the device name.
        kind: output (speakers) or input (microphone).
    """
    dev = await _t(audio.set_default_device, name, "sink" if kind == "output" else "source")
    return _ok(f"Switched {kind} to {dev.name}.", dev.__dict__)


# ---------------------------------------------------------------------------
# Media
# ---------------------------------------------------------------------------

@tool(risk=Risk.LOW, category="media")
@_friendly
async def media_control(action: Literal["play", "pause", "toggle", "next", "previous", "stop"],
                        player: str | None = None) -> ToolResult:
    """Control music/video playback in the active player (Spotify, browser, mpv...).

    Args:
        action: play, pause, toggle, next, previous or stop.
        player: Target a specific player, e.g. "spotify".
    """
    name = await _t(media.control, action, player)
    words = {"play": "Playing", "pause": "Paused", "toggle": "Toggled playback", "next": "Skipped",
             "previous": "Went back", "stop": "Stopped"}
    return _ok(f"{words.get(action, 'Done')} on {name.split('.')[0]}.", {"player": name})


@tool(risk=Risk.SAFE, category="media")
@_friendly
async def now_playing(player: str | None = None) -> ToolResult:
    """What song or video is playing right now."""
    np = await _t(media.now_playing, player)
    if not np.get("title"):
        return _ok(f"{np['player']} is {np['status'].lower()}, no track info.", np)
    by = f" by {np['artist']}" if np.get("artist") else ""
    pos = f" ({np['position']} of {np['length']})" if np.get("length") else ""
    return _ok(f"{np['status']}: {np['title']}{by} in {np['player']}{pos}.", np)


@tool(risk=Risk.LOW, category="media")
@_friendly
async def media_seek(seconds: float, relative: bool = True, player: str | None = None) -> ToolResult:
    """Skip forward/back in the current track, or jump to a position.

    Args:
        seconds: Seconds to move (negative = back), or the absolute position if relative=false.
        relative: Move relative to the current position.
    """
    await _t(media.seek, seconds, relative, player)
    if relative:
        return _ok(f"{'Forward' if seconds >= 0 else 'Back'} {abs(seconds):g} seconds.")
    return _ok(f"Jumped to {seconds:g} seconds.")


@tool(risk=Risk.LOW, category="media")
@_friendly
async def media_shuffle(on: bool | None = None, player: str | None = None) -> ToolResult:
    """Turn shuffle on/off (omit to toggle)."""
    st = await _t(media.shuffle, on, player)
    return _ok(f"Shuffle is {st.lower()}.")


# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------

@tool(risk=Risk.SAFE, category="network")
@_friendly
async def network_status() -> ToolResult:
    """Wi-Fi/ethernet connection, signal and internet connectivity."""
    st = await _t(network.status)
    if st["wifi"]:
        txt = f"Connected to Wi-Fi {st['wifi']}" + (f" with {st['signal']}% signal" if st["signal"] is not None else "")
    elif st["ethernet"]:
        txt = "Connected by ethernet"
    else:
        txt = "Not connected" + ("" if st["wifi_radio"] else "; Wi-Fi is off")
    conn = {"full": "internet works", "limited": "but internet is limited", "portal": "behind a login portal",
            "none": "with no internet"}.get(st["connectivity"], "")
    return _ok(f"{txt}{', ' + conn if conn else ''}.", st)


@tool(risk=Risk.LOW, category="network")
@_friendly
async def wifi(ctx: ToolContext, on: bool) -> ToolResult:
    """Turn Wi-Fi on or off."""
    if not on:
        await ctx.require(Risk.MEDIUM, "turn Wi-Fi off (this also cuts my internet connection)", tool="wifi")
    await _t(network.set_wifi, on)
    return _ok(f"Wi-Fi {'on' if on else 'off'}.")


@tool(risk=Risk.SAFE, category="network")
@_friendly
async def list_wifi_networks(rescan: bool = False) -> ToolResult:
    """Nearby Wi-Fi networks with signal strength."""
    nets = await _t(network.list_networks, True if rescan else None)  # None: scan only if results are stale
    if not nets:
        return _ok("I don't see any Wi-Fi networks.", [])
    txt = ", ".join(f"{w.ssid.strip()} {w.signal}%" + (" (connected)" if w.in_use else "") for w in nets[:8])
    return _ok(f"Nearby networks: {txt}.", [w.__dict__ for w in nets])


@tool(risk=Risk.LOW, category="network")
@_friendly
async def connect_wifi(ctx: ToolContext, name: str, password: str | None = None) -> ToolResult:
    """Connect to a Wi-Fi network by (approximate) name.

    Args:
        name: Network name; fuzzy matched against nearby and saved networks.
        password: Only for a new network.
    """
    ssid, saved = await _t(network.resolve_wifi, name)
    await ctx.require(Risk.MEDIUM, f"connect to Wi-Fi '{ssid.strip()}'", tool="connect_wifi")
    await _t(network.connect_wifi, ssid, password, saved)
    return _ok(f"Connected to {ssid.strip()}.", {"ssid": ssid})


@tool(risk=Risk.LOW, category="network")
@_friendly
async def disconnect_wifi(ctx: ToolContext) -> ToolResult:
    """Disconnect from the current Wi-Fi network."""
    await ctx.require(Risk.MEDIUM, "disconnect Wi-Fi (this also cuts my internet connection)", tool="disconnect_wifi")
    name = await _t(network.disconnect_wifi)
    return _ok(f"Disconnected from {name}.")


@tool(risk=Risk.LOW, category="network")
@_friendly
async def vpn(ctx: ToolContext, on: bool, name: str = "") -> ToolResult:
    """Connect or disconnect a VPN (NetworkManager VPN/WireGuard or Tailscale).

    Args:
        on: true to connect, false to disconnect.
        name: VPN name; may be empty if only one is configured.
    """
    vpns = await _t(network.list_vpns)
    if not vpns:
        return _ok("No VPNs are configured.")
    await ctx.require(Risk.MEDIUM, f"{'connect' if on else 'disconnect'} VPN {name or vpns[0]['name']}", tool="vpn")
    used = await _t(network.set_vpn, name, on)
    return _ok(f"VPN {used} {'connected' if on else 'disconnected'}.")


@tool(risk=Risk.SAFE, category="network")
@_friendly
async def ip_address(public: bool = False) -> ToolResult:
    """Local IP addresses and gateway; public=true also looks up the public IP."""
    info = await _t(network.ip_info, public)
    ips = [f"{ifc} {a[0]}" for ifc, a in info["interfaces"].items()]
    txt = "Local IP: " + (", ".join(ips) or "none")
    if info.get("public_ip"):
        txt += f". Public IP: {info['public_ip']}"
    return _ok(txt + ".", info)


@tool(risk=Risk.LOW, category="network")
@_friendly
async def speed_test(megabytes: int = 10) -> ToolResult:
    """Measure download speed and latency (downloads ~10 MB)."""
    r = await _t(network.speedtest, megabytes)
    return _ok(f"Download speed about {r['mbps']} megabits per second, latency {r['latency_ms']} ms.", r)


# ---------------------------------------------------------------------------
# Bluetooth
# ---------------------------------------------------------------------------

@tool(risk=Risk.LOW, category="bluetooth")
@_friendly
async def bluetooth(on: bool) -> ToolResult:
    """Turn Bluetooth on or off."""
    await _t(bt.set_power, on)
    return _ok(f"Bluetooth {'on' if on else 'off'}.")


@tool(risk=Risk.SAFE, category="bluetooth")
@_friendly
async def bluetooth_devices() -> ToolResult:
    """Paired Bluetooth devices and which are connected."""
    devs = await _t(bt.list_devices)
    if not devs:
        return _ok("No paired Bluetooth devices.", [])
    on = await _t(bt.powered)
    txt = ", ".join(f"{d.name}{' (connected)' if d.connected else ''}" for d in devs)
    return _ok(f"Bluetooth is {'on' if on else 'off'}. Paired: {txt}.", [d.__dict__ for d in devs])


@tool(risk=Risk.LOW, category="bluetooth")
@_friendly
async def bluetooth_connect(name: str) -> ToolResult:
    """Connect a paired Bluetooth device by approximate name, e.g. "buds"."""
    d = await _t(bt.connect, name)
    return _ok(f"Connected to {d.name}.", d.__dict__)


@tool(risk=Risk.LOW, category="bluetooth")
@_friendly
async def bluetooth_disconnect(name: str | None = None) -> ToolResult:
    """Disconnect a Bluetooth device (or all connected devices if no name)."""
    names = await _t(bt.disconnect, name)
    return _ok(f"Disconnected {', '.join(names)}." if names else "Nothing was connected.")


# ---------------------------------------------------------------------------
# Display
# ---------------------------------------------------------------------------

@tool(risk=Risk.SAFE, category="display")
@_friendly
async def get_brightness() -> ToolResult:
    """Current screen brightness."""
    b = await _t(display.get_brightness)
    return _ok(f"Brightness is {b}%.", {"percent": b})


@tool(risk=Risk.LOW, category="display")
@_friendly
async def set_brightness(percent: int) -> ToolResult:
    """Set screen brightness (0-100; never goes fully black)."""
    b = await _t(display.set_brightness, percent)
    return _ok(f"Brightness set to {b}%.", {"percent": b})


@tool(risk=Risk.LOW, category="display")
@_friendly
async def change_brightness(delta: int) -> ToolResult:
    """Raise or lower brightness by percentage points, e.g. 10 or -20."""
    b = await _t(display.change_brightness, delta)
    return _ok(f"Brightness {b}%.", {"percent": b})


@tool(risk=Risk.LOW, category="display")
@_friendly
async def keyboard_backlight(on: bool | None = None, level: int | None = None) -> ToolResult:
    """Turn the keyboard backlight on/off or set its level (0-100)."""
    await _t(display.set_keyboard_backlight, level, on)
    return _ok("Keyboard backlight " + (f"set to {level}%." if level is not None else ("on." if on in (None, True) else "off.")))


@tool(risk=Risk.LOW, category="display")
@_friendly
async def night_light(on: bool, temperature: int | None = None) -> ToolResult:
    """Warm the screen colours (night light / blue-light filter).

    Args:
        on: true to enable, false to disable.
        temperature: Colour temperature in kelvin, 1500-6500 (lower = warmer). Default 4000.
    """
    backend = await _t(display.night_light, on, temperature)
    return _ok(f"Night light {'on' if on else 'off'}.", {"backend": backend})


@tool(risk=Risk.LOW, category="display")
@_friendly
async def do_not_disturb(on: bool | None = None) -> ToolResult:
    """Silence notifications (do not disturb). Omit `on` to ask the current state."""
    state, backend = await _t(display.do_not_disturb, on)
    return _ok(f"Do not disturb is {'on' if state else 'off'}.", {"on": state, "backend": backend})


# ---------------------------------------------------------------------------
# Power
# ---------------------------------------------------------------------------

@tool(risk=Risk.SAFE, category="power")
@_friendly
async def get_battery() -> ToolResult:
    """Battery level, charging state and time remaining."""
    b = await _t(power.battery)
    return _ok(power.describe_battery(b), b)


@tool(risk=Risk.LOW, category="power")
@_friendly
async def power_profile(profile: str | None = None) -> ToolResult:
    """Get or set the power profile: power-saver, balanced or performance."""
    if profile:
        p = await _t(power.set_profile, profile)
        return _ok(f"Power profile set to {p}.")
    cur, all_ = await _t(power.get_profile)
    return _ok(f"Power profile is {cur}. Options: {', '.join(all_)}.", {"current": cur, "available": all_})


@tool(risk=Risk.HIGH, category="power", confirm="Put the computer to sleep")
@_friendly
async def suspend() -> ToolResult:
    """Suspend (sleep) the computer."""
    await _t(power.power_action, "suspend")
    return _ok("Going to sleep.")


@tool(risk=Risk.HIGH, category="power", confirm="Hibernate the computer")
@_friendly
async def hibernate() -> ToolResult:
    """Hibernate the computer."""
    await _t(power.power_action, "hibernate")
    return _ok("Hibernating.")


@tool(risk=Risk.HIGH, category="power", confirm="Reboot the computer (unsaved work will be lost)")
@_friendly
async def reboot(delay_minutes: int = 0) -> ToolResult:
    """Restart the computer, optionally after N minutes."""
    r = await _t(power.power_action, "reboot", delay_minutes)
    return _ok("Restarting now." if not delay_minutes else f"Restarting in {delay_minutes} minutes.", r)


@tool(risk=Risk.HIGH, category="power", confirm="Shut down the computer (unsaved work will be lost)")
@_friendly
async def shutdown(delay_minutes: int = 0) -> ToolResult:
    """Power off the computer, optionally after N minutes."""
    r = await _t(power.power_action, "poweroff", delay_minutes)
    return _ok("Shutting down." if not delay_minutes else f"Shutting down in {delay_minutes} minutes.", r)


@tool(risk=Risk.LOW, category="power")
@_friendly
async def cancel_shutdown() -> ToolResult:
    """Cancel a scheduled shutdown or reboot."""
    await _t(power.cancel_shutdown)
    return _ok("Cancelled the scheduled shutdown.")


@tool(risk=Risk.LOW, category="power")
@_friendly
async def keep_awake(minutes: int = 60) -> ToolResult:
    """Stop the screen from locking and the computer from sleeping for N minutes (0 = stop)."""
    if minutes <= 0:
        stopped = await _t(power.stop_keep_awake)
        return _ok("Normal sleep settings are back." if stopped else "Keep-awake wasn't on.")
    await _t(power.keep_awake, minutes)
    return _ok(f"I'll keep the computer awake for {minutes} minutes.")


# ---------------------------------------------------------------------------
# Packages
# ---------------------------------------------------------------------------

@tool(risk=Risk.SAFE, category="packages")
@_friendly
async def search_packages(query: str, limit: int = 8) -> ToolResult:
    """Search installable software (system repos, AUR, Flatpak)."""
    pkgs = await _t(packages.search, query, limit)
    if not pkgs:
        return _ok(f"No packages found for {query}.", [])
    txt = "; ".join(f"{p.name} ({p.source}){' installed' if p.installed else ''}" for p in pkgs[:5])
    return _ok(f"Found: {txt}.", [p.to_dict() for p in pkgs])


@tool(risk=Risk.SAFE, category="packages")
@_friendly
async def package_info(name: str) -> ToolResult:
    """Details about a package and whether it is installed."""
    inst = await _t(packages.is_installed, name)
    txt = await _t(packages.info, name)
    return _ok(f"{name} is {'installed' if inst else 'not installed'}.\n{txt}", {"installed": inst})


async def _run_pkg(cmd: str, label: str, wait: float | None = None) -> ToolResult:
    from incanta.safety import shell
    from incanta.system._util import cfg

    res = await shell.execute(cmd, timeout=float(wait or cfg("packages.wait_seconds", 25)), label=label)
    if res.running:
        return _ok(f"{label} is running in the background as job {res.job_id}; I'll tell you when it's done.",
                   res.to_dict())
    if not res.ok:
        return ToolResult(ok=False, output=f"{label} failed (exit {res.rc}).\n{res.output[-1500:]}", data=res.to_dict())
    return _ok(f"{label} finished.", res.to_dict())


@tool(risk=Risk.LOW, category="packages")
@_friendly
async def install_package(ctx: ToolContext, names: list[str], source: Literal["auto", "repo", "aur", "flatpak"] = "auto") -> ToolResult:
    """Install software. Asks first; AUR packages need stronger confirmation.

    Args:
        names: Package names (use search_packages first if unsure).
        source: Where from; auto picks the official repos first.
    """
    todo = [n for n in names if not await _t(packages.is_installed, n)]
    if not todo:
        return _ok(f"{', '.join(names)} {'is' if len(names) == 1 else 'are'} already installed.")
    src = source if source != "auto" else await _t(packages.source_of, todo[0])
    cmd = packages.install_command(todo, src)
    if src == "aur":
        await ctx.require(Risk.HIGH, f"install {', '.join(todo)} from the AUR (community build scripts, "
                                     f"not reviewed) with `{cmd}`", tool="install_package")
    else:
        await ctx.require(Risk.MEDIUM, f"install {', '.join(todo)} from {src} with `{cmd}`", tool="install_package")
    return await _run_pkg(cmd, f"Installing {', '.join(todo)}")


@tool(risk=Risk.LOW, category="packages")
@_friendly
async def remove_package(ctx: ToolContext, names: list[str]) -> ToolResult:
    """Uninstall software (refuses core system packages)."""
    present = [n for n in names if await _t(packages.is_installed, n)]
    if not present:
        return _ok(f"{', '.join(names)} {'is' if len(names) == 1 else 'are'} not installed.")
    cmd = packages.remove_command(present)
    if not cmd:
        raise CommandError("I don't know how to remove packages on this system.")
    await ctx.require(Risk.HIGH, f"uninstall {', '.join(present)} with `{cmd}`", tool="remove_package")
    return await _run_pkg(cmd, f"Removing {', '.join(present)}")


@tool(risk=Risk.SAFE, category="packages")
@_friendly
async def check_updates() -> ToolResult:
    """How many software updates are available."""
    pend = await _t(packages.pending_updates)
    total = sum(len(v) for v in pend.values())
    if not total:
        return _ok("Everything is up to date.", pend)
    parts = ", ".join(f"{len(v)} {k}" for k, v in pend.items() if v)
    return _ok(f"{total} updates available ({parts}).", pend)


@tool(risk=Risk.LOW, category="packages")
@_friendly
async def update_system(ctx: ToolContext) -> ToolResult:
    """Update all installed software. Shows the number of updates and asks first."""
    pend = await _t(packages.pending_updates)
    total = sum(len(v) for v in pend.values())
    if not total and pend:
        return _ok("Everything is already up to date.")
    cmd = packages.update_command()
    await ctx.require(Risk.HIGH, f"update {total or 'all'} packages with `{cmd}`", tool="update_system")
    return await _run_pkg(cmd, f"System update ({total} packages)", wait=20)


# ---------------------------------------------------------------------------
# Processes / info
# ---------------------------------------------------------------------------

@tool(risk=Risk.SAFE, category="processes")
@_friendly
async def top_processes(by: Literal["cpu", "memory"] = "cpu", count: int = 5) -> ToolResult:
    """Programs using the most CPU or memory (grouped by app)."""
    groups = await _t(processes.top, count, "cpu" if by == "cpu" else "mem")
    if by == "cpu":
        txt = ", ".join(f"{g.name} {g.cpu:.0f}%" for g in groups)
    else:
        txt = ", ".join(f"{g.name} {human_bytes(g.rss)}" for g in groups)
    return _ok(f"Top by {by}: {txt}.", [g.to_dict() for g in groups])


@tool(risk=Risk.LOW, category="processes")
@_friendly
async def kill_process(ctx: ToolContext, name: str, force: bool = False) -> ToolResult:
    """Close/kill a program by name (asks with the exact process list; never kills session processes).

    Args:
        name: Program name, e.g. "chrome" or "spotify".
        force: SIGKILL instead of a polite SIGTERM (use only if it is frozen).
    """
    pname, pids = await _t(processes.plan_kill, name)
    shown = ", ".join(map(str, pids[:12])) + (f" … ({len(pids)} total)" if len(pids) > 12 else "")
    await ctx.require(Risk.HIGH, f"{'force-kill' if force else 'terminate'} {pname} "
                                 f"({len(pids)} process{'es' * (len(pids) != 1)}: pids {shown}); unsaved work is lost",
                      tool="kill_process")
    gone, alive = await _t(processes.kill, pids, force)
    if alive:
        return ToolResult(ok=False, output=f"{pname}: {len(gone)} stopped but {len(alive)} still running. "
                                           "Say 'force kill' to make sure.", data={"alive": alive})
    return _ok(f"Closed {pname}.", {"pids": gone})


@tool(risk=Risk.SAFE, category="system")
@_friendly
async def system_info() -> ToolResult:
    """CPU, memory, disks, temperatures and uptime at a glance."""
    o = await _t(sysinfo.overview)
    mem = o["memory"]
    root = next((d for d in o["disks"] if d["mount"] == "/"), o["disks"][0] if o["disks"] else None)
    ctemp = sysinfo.cpu_temp(o["temperatures"])
    txt = (f"Up {o['uptime']}. CPU {o['cpu_percent']:.0f}% busy, memory {mem['used_percent']}% used"
           + (f", {human_bytes(root['free'])} free on {root['mount']}" if root else "")
           + (f", CPU at {ctemp:.0f}°C" if ctemp else "") + ".")
    return _ok(txt, o)


@tool(risk=Risk.SAFE, category="system")
@_friendly
async def disk_space() -> ToolResult:
    """Free space on each disk."""
    ds = await _t(sysinfo.disks)
    txt = "; ".join(f"{d['mount']}: {human_bytes(d['free'])} free of {human_bytes(d['total'])} ({d['percent']}% used)" for d in ds)
    return _ok(txt or "No disks found.", ds)


@tool(risk=Risk.SAFE, category="system")
@_friendly
async def biggest_folders(path: str = "~", count: int = 8) -> ToolResult:
    """What is taking up space inside a folder (largest subfolders first)."""
    entries, complete = await _t(sysinfo.biggest_dirs, path, count)
    if not entries:
        return _ok(f"{path} looks empty.", [])
    import os as _os

    txt = ", ".join(f"{_os.path.basename(p)} {human_bytes(s)}" for p, s in entries[:6])
    return _ok(f"Largest in {path}: {txt}." + ("" if complete else " (partial: the scan timed out)"),
               [{"path": p, "bytes": s, "size": human_bytes(s)} for p, s in entries])


@tool(risk=Risk.LOW, category="system")
@_friendly
async def notify(title: str, body: str = "", urgency: Literal["low", "normal", "critical"] = "normal") -> ToolResult:
    """Show a desktop notification."""
    await _t(notifications.notify, title, body, urgency)
    return _ok("Notification shown.")


# ---------------------------------------------------------------------------
# Undo
# ---------------------------------------------------------------------------

@tool(risk=Risk.LOW, category="safety")
@_friendly
async def undo_last(count: int = 1) -> ToolResult:
    """Undo the most recent reversible action(s): trash, move, rename, copy, file write, volume, brightness."""
    from incanta.safety import undo

    msg = await _t(undo.undo_last, count)
    return ToolResult(ok=not msg.startswith("Couldn't"), output=msg)


@tool(risk=Risk.SAFE, category="safety")
@_friendly
async def undo_history(limit: int = 5) -> ToolResult:
    """Recent actions that can be undone."""
    from incanta.safety import undo

    entries = await _t(undo.list_entries, limit)
    if not entries:
        return _ok("There's nothing to undo.", [])
    return _ok("Undoable: " + "; ".join(e["description"] for e in entries) + ".", entries)
