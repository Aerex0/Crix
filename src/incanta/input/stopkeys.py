"""Stop keys: ways to hear "Esc twice" (and a one-press stop chord) from any app.

A Wayland client can't see global keys, so each backend asks someone who can:

  * :class:`HyprlandStopKeys` registers two binds over Hyprland IPC at start and
    removes them at exit: ``Escape`` *non-consuming* (the focused app still gets
    its Esc) and ``SUPER+Escape``. Both fire Hyprland's ``event`` dispatcher,
    which writes ``custom>>incanta:esc`` to the event socket (``.socket2.sock``)
    that we read on a thread: no process is spawned per key press, so the time
    between two presses is measured to the millisecond. If the event socket
    can't be read, the stop chord runs ``incanta ptt cancel`` instead.
  * :class:`PortalStopKeys` binds a stop shortcut through the
    ``org.freedesktop.portal.GlobalShortcuts`` portal (GNOME, KDE).
  * :class:`EvdevStopKeys` reads keyboards directly, listen-only, when
    ``/dev/input`` is readable without root.

Each backend calls ``on_signal("esc")`` for one Escape press and
``on_signal("stop")`` for the stop chord; the kill switch does the counting.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable
from pathlib import Path
from typing import Any

log = logging.getLogger("incanta.input.stopkeys")

Signal = Callable[[str], None]

EVENT_ESC = "incanta:esc"
EVENT_STOP = "incanta:stop"
DESC_ESC = "Incanta: Esc twice stops"
DESC_STOP = "Incanta: stop"
STOP_CHORD = ("SUPER", "Escape")


class StopKeyError(RuntimeError):
    """A backend could not bind its keys."""


class StopKeyBackend(ABC):
    name = "none"

    @abstractmethod
    def arm(self, on_signal: Signal) -> str:
        """Bind the keys; return a human description ("Esc twice or Super+Esc"). Raise StopKeyError."""

    @abstractmethod
    def disarm(self) -> None:
        """Remove what :meth:`arm` installed. Must be safe to call twice."""


# ---------------------------------------------------------------------------
# Hyprland
# ---------------------------------------------------------------------------

LUA_GLOBAL = "__incanta_stop_keys"


def lua_unbind() -> str:
    """Lua that removes our binds (kept in a global so a later run can clean up too)."""
    return (
        f"if {LUA_GLOBAL} then for _, b in ipairs({LUA_GLOBAL}) do pcall(function() b:remove() end) end "
        f"{LUA_GLOBAL} = nil end return 'ok'"
    )


def lua_bind(*, esc: bool = True, via_exec: str | None = None) -> str:
    """Lua for ``repl``: drop old binds, then bind Escape (non-consuming) and Super+Escape."""
    stop = f'hl.dsp.exec_cmd("{via_exec}")' if via_exec else f'hl.dsp.event("{EVENT_STOP}")'
    binds = []
    if esc and not via_exec:
        binds.append(f'hl.bind("Escape", hl.dsp.event("{EVENT_ESC}"), {{ non_consuming = true, description = "{DESC_ESC}" }})')
    binds.append(f'hl.bind("{STOP_CHORD[0]} + {STOP_CHORD[1]}", {stop}, {{ description = "{DESC_STOP}" }})')
    clean = lua_unbind().removesuffix(" return 'ok'")
    return f"{clean} {LUA_GLOBAL} = {{ {', '.join(binds)} }} return #{LUA_GLOBAL}"


def legacy_bind(*, esc: bool = True, via_exec: str | None = None) -> list[str]:
    """``keyword`` requests for pre-Lua Hyprland (``bindnd`` = non-consuming + description)."""
    stop = f"exec,{via_exec}" if via_exec else f"event,{EVENT_STOP}"
    cmds = []
    if esc and not via_exec:
        cmds.append(f"keyword bindnd ,Escape,{DESC_ESC},event,{EVENT_ESC}")
    cmds.append(f"keyword bindd {STOP_CHORD[0]},{STOP_CHORD[1]},{DESC_STOP},{stop}")
    return cmds


def legacy_unbind(*, esc: bool = True) -> list[str]:
    return (["keyword unbind ,Escape"] if esc else []) + [f"keyword unbind {STOP_CHORD[0]},{STOP_CHORD[1]}"]


def ours(bind: dict[str, Any]) -> bool:
    return str(bind.get("description", "")).startswith("Incanta")


def bound_keys(binds: list[dict[str, Any]]) -> tuple[bool, bool]:
    """(Escape bound non-consuming by us, stop chord bound by us) from ``binds -j``."""
    esc = any(ours(b) and str(b.get("key")) == "Escape" and int(b.get("modmask", 0)) == 0 and b.get("non_consuming")
              for b in binds)
    chord = any(ours(b) and str(b.get("key")) == "Escape" and int(b.get("modmask", 0)) == 64 for b in binds)
    return esc, chord


def foreign_escape(binds: list[dict[str, Any]]) -> bool:
    """Does the user already bind plain Escape? (legacy ``unbind`` would remove theirs too)."""
    return any(str(b.get("key")) == "Escape" and int(b.get("modmask", 0)) == 0 and not ours(b) for b in binds)


def parse_event_line(line: str) -> str | None:
    """``custom>>incanta:esc`` -> "esc"; ``configreloaded>>`` -> "reload"; else None."""
    name, _, data = line.strip().partition(">>")
    if name == "custom":
        data = data.strip()
        if data.endswith(EVENT_ESC):
            return "esc"
        if data.endswith(EVENT_STOP):
            return "stop"
    elif name == "configreloaded":
        return "reload"
    return None


class HyprlandStopKeys(StopKeyBackend):
    name = "hyprland"

    def __init__(self, request: Callable[[str], str] | None = None, dialect: str | None = None,
                 events_path: Path | None = None, open_events: Callable[[], Any] | None = None,
                 exec_fallback: str | None = None) -> None:
        if request is None or dialect is None:
            from incanta.desktop.hyprland import HyprlandAdapter

            adapter = HyprlandAdapter()
            request = request or adapter.request
            dialect = dialect or adapter.dialect
            events_path = events_path or adapter.socket_path.with_name(".socket2.sock")
        self.request = request
        self.dialect = dialect
        self.events_path = events_path
        self._open_events = open_events
        self.exec_fallback = exec_fallback or _incanta_cancel_command()
        self._on_signal: Signal | None = None
        self._esc = False
        self._armed = False
        self._stop = threading.Event()
        self._reader: threading.Thread | None = None
        self._sock: Any = None
        self._raw: socket.socket | None = None

    # -- IPC helpers ---------------------------------------------------
    def _binds(self) -> list[dict[str, Any]]:
        try:
            data = json.loads(self.request("j/binds") or "[]")
        except (json.JSONDecodeError, OSError):
            return []
        return data if isinstance(data, list) else []

    def _install(self, *, via_exec: bool) -> None:
        exec_cmd = self.exec_fallback if via_exec else None
        if self.dialect == "lua":
            self.request("repl " + lua_bind(esc=self._esc, via_exec=exec_cmd))
        else:
            for cmd in legacy_bind(esc=self._esc, via_exec=exec_cmd):
                self.request(cmd)

    def _connect_events(self) -> Any:
        if self._open_events is not None:
            return self._open_events()
        if self.events_path is None or not self.events_path.exists():
            raise OSError("hyprland event socket not found")
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(str(self.events_path))
        self._raw = s
        return s.makefile("r", encoding="utf-8", errors="replace")

    # -- StopKeyBackend --------------------------------------------------
    def arm(self, on_signal: Signal) -> str:
        self._on_signal = on_signal
        try:
            self._sock = self._connect_events()
        except OSError as exc:
            log.info("hyprland events unreadable (%s); stop chord runs a command instead", exc)
            self._sock = None
        via_exec = self._sock is None
        # Legacy unbind removes every plain-Escape bind, so leave Escape alone if the user has one.
        self._esc = not via_exec and (self.dialect == "lua" or not foreign_escape(self._binds()))
        self.disarm_binds()
        self._install(via_exec=via_exec)
        esc, chord = bound_keys(self._binds())
        if not chord:
            self.disarm()
            raise StopKeyError("hyprland did not accept the stop keybinds")
        self._armed = True
        if self._sock is not None:
            self._stop.clear()
            self._reader = threading.Thread(target=self._read, name="incanta-hypr-events", daemon=True)
            self._reader.start()
        return ("Esc twice or Super+Esc" if esc and self._esc else "Super+Esc") + " (hyprland)"

    def disarm_binds(self) -> None:
        try:
            if self.dialect == "lua":
                self.request("repl " + lua_unbind())
            elif any(ours(b) for b in self._binds()):
                for cmd in legacy_unbind(esc=self._esc):
                    self.request(cmd)
        except Exception as exc:  # noqa: BLE001
            log.debug("hyprland unbind failed: %s", exc)

    def disarm(self) -> None:
        self._stop.set()
        raw, self._raw = self._raw, None
        if raw is not None:
            try:
                raw.shutdown(socket.SHUT_RDWR)  # unblocks the reader thread
                raw.close()
            except OSError:
                pass
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:  # noqa: BLE001
                pass
            self._sock = None
        if self._armed or self._esc:
            self.disarm_binds()
        self._armed = False

    def handle_line(self, line: str) -> None:
        sig = parse_event_line(line)
        if sig == "reload":
            # A config reload drops runtime binds: put ours back.
            if self._armed:
                self._install(via_exec=False)
            return
        if sig and self._on_signal is not None:
            self._on_signal(sig)

    def _read(self) -> None:
        sock = self._sock
        try:
            for line in sock:
                if self._stop.is_set():
                    break
                self.handle_line(line)
        except Exception as exc:  # noqa: BLE001
            if not self._stop.is_set():
                log.warning("hyprland event socket closed: %s", exc)
        if not self._stop.is_set() and self._on_signal is not None:
            # Losing the stop key while driving is a stop: there would be no other way.
            self._on_signal("lost")


def _incanta_cancel_command() -> str:
    exe = shutil.which("incanta") or "incanta"
    return f"{exe} ptt cancel"


# ---------------------------------------------------------------------------
# GlobalShortcuts portal
# ---------------------------------------------------------------------------

PORTAL_SHORTCUT_ID = "incanta-stop"
PORTAL_TRIGGER = "LOGO+Escape"


class PortalStopKeys(StopKeyBackend):
    """Stop shortcut through the GlobalShortcuts portal (see ``incanta.input.portal``).

    The compositor decides the final keys (GNOME and KDE show a dialog the first
    time), so the binding only counts when the portal reports a non-empty
    ``trigger_description`` for our shortcut.
    """

    name = "portal"

    def __init__(self, client: Any = None) -> None:
        self.client = client

    def arm(self, on_signal: Signal) -> str:
        from incanta.input.portal import PortalError, get_portal

        client = self.client or get_portal()
        if client is None:
            raise StopKeyError("no portal helper (needs PyGObject in the system python)")
        try:
            trigger = client.bind_shortcut(PORTAL_SHORTCUT_ID, "Stop Incanta", PORTAL_TRIGGER,
                                           on_activated=lambda sid: on_signal("stop") if sid == PORTAL_SHORTCUT_ID else None)
        except PortalError as exc:
            raise StopKeyError(str(exc)) from exc
        if not trigger.strip():
            raise StopKeyError("the compositor bound no keys to the stop shortcut")
        self.client = client
        return f"{trigger.strip()} (portal)"

    def disarm(self) -> None:
        if self.client is not None:
            try:
                self.client.close_shortcuts()
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------------------
# evdev
# ---------------------------------------------------------------------------


class EvdevStopKeys(StopKeyBackend):
    name = "evdev"

    def __init__(self, devices: list[Any] | None = None, listener_factory: Callable[..., Any] | None = None) -> None:
        self.devices = devices
        self.listener_factory = listener_factory
        self.listener: Any = None
        self.extra: list[Callable[[Any], None]] = []

    def arm(self, on_signal: Signal) -> str:
        from incanta.input.evdev import EvdevListener, readable_devices

        devices = readable_devices(self.devices)
        keyboards = [d for d in devices if d.keyboard]
        if not keyboards:
            raise StopKeyError("no keyboard in /dev/input is readable without root (join the `input` group)")

        def on_event(ev: Any) -> None:
            if ev.kind == "esc":
                on_signal("esc")
            for fn in self.extra:
                fn(ev)

        factory = self.listener_factory or EvdevListener
        self.listener = factory(devices, on_event)
        if not self.listener.start():
            raise StopKeyError("could not open any input device")
        return f"Esc twice (evdev, {len(keyboards)} keyboard{'s' if len(keyboards) != 1 else ''})"

    def disarm(self) -> None:
        if self.listener is not None:
            self.listener.stop()
            self.listener = None


def default_backends() -> list[StopKeyBackend]:
    """Best first: compositor binds, then the portal, then raw devices."""
    out: list[StopKeyBackend] = []
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        try:
            out.append(HyprlandStopKeys())
        except Exception as exc:  # noqa: BLE001
            log.debug("hyprland stop keys unavailable: %s", exc)
    out.append(PortalStopKeys())
    out.append(EvdevStopKeys())
    return out
