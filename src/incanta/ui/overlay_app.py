#!/usr/bin/env python3
"""Incanta's floating pill: shows that Incanta is running and takes typed commands.

Runs under the *system* Python (needs PyGObject + GTK 3, optionally
gtk-layer-shell), not inside Incanta's venv. Uses only the stdlib and gi.

It follows the Incanta server's ``/events`` Server-Sent-Events stream and shows:
  * the pill: an orb whose colour and motion follow the state, a status line,
    a text box (on hover, a click, or the open-input hotkey) and a stop button.
    Drag it anywhere; it starts at the top centre and remembers where it was left,
  * cards under the pill for long replies, notices, errors and Yes / No questions,
  * the companion cursor: a second pointer on a full-screen, click-through
    layer per monitor that flies to where Incanta is about to act, guide-mode
    ink and the countdown pill (Cancel / Now) for confirmations.

Only the pill and its cards take input; the rest of the screen stays click-through.

    /usr/bin/python3 overlay_app.py --url http://127.0.0.1:7777
"""

from __future__ import annotations

import argparse
import http.client
import json
import math
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Pango", "1.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

try:
    gi.require_version("GtkLayerShell", "0.1")
    from gi.repository import GtkLayerShell  # noqa: E402
except (ValueError, ImportError):  # pragma: no cover - depends on the system
    GtkLayerShell = None

import cairo  # noqa: E402  (pycairo ships with PyGObject)

from pathlib import Path  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from companion import CompanionModel, Ink, Monitor, to_local  # noqa: E402  (stdlib-only sibling)
from pill import Placement, fits_in_pill, is_busy, label_for, load_placement, pick_monitor, save_placement  # noqa: E402

STATES = {
    # state: (colours inner->outer, speed, label colour)
    "idle": (((0.66, 0.55, 1.0), (0.42, 0.36, 0.95), (0.13, 0.80, 0.93)), 0.6, "#b4b2c8"),
    "listening": (((0.55, 0.95, 1.0), (0.13, 0.83, 0.93), (0.65, 0.55, 0.98)), 1.4, "#22d3ee"),
    "thinking": (((1.0, 0.55, 0.80), (0.93, 0.29, 0.60), (0.39, 0.40, 0.95)), 2.6, "#f472b6"),
    "acting": (((1.0, 0.80, 0.40), (0.96, 0.62, 0.04), (0.93, 0.29, 0.60)), 2.0, "#fbbf24"),
    "speaking": (((0.55, 1.0, 0.85), (0.20, 0.83, 0.60), (0.13, 0.75, 0.93)), 1.6, "#34d399"),
    "error": (((1.0, 0.55, 0.60), (0.96, 0.25, 0.37), (0.98, 0.45, 0.09)), 0.8, "#fb7185"),
    "offline": (((0.55, 0.55, 0.62), (0.35, 0.35, 0.42), (0.25, 0.25, 0.32)), 0.3, "#8b8a9e"),
}
RISK = ["safe", "low", "medium", "high"]
RISK_COL = ["#34d399", "#60a5fa", "#f59e0b", "#f43f5e"]

CSS = b"""
window, .root { background: transparent; }
window * { font-family: "Rubik", "Inter", sans-serif; }
.status {
  background-color: rgba(252, 248, 252, 0.94);
  border-radius: 999px;
  padding: 4px 14px;
  box-shadow: 0 4px 16px rgba(0, 0, 0, 0.22);
}
.status.with-stop { padding: 3px 4px 3px 14px; }
.status-label { color: #3a2d4d; font-size: 13px; font-weight: 600; }
button.stop {
  min-width: 22px; min-height: 22px; padding: 0; border-radius: 999px; border: none;
  background-image: none; box-shadow: none; text-shadow: none;
  background-color: #2b2140; color: #ffffff; font-size: 9px;
}
button.stop:hover { background-color: #e11d48; }
.ask-ring {
  background-image: linear-gradient(120deg, #a88cff, #6b5cf2 45%, #22ccee);
  border-radius: 999px;
  padding: 2px;
  box-shadow: 0 6px 20px rgba(107, 92, 242, 0.35);
}
entry.ask {
  background-color: #f7f3ff; background-image: none; color: #3b2c63; caret-color: #6b5cf2;
  border: none; border-radius: 999px; box-shadow: none;
  padding: 3px 14px; min-height: 22px; font-size: 12.5px; font-weight: 500;
}
.card {
  background-color: rgba(246, 245, 250, 0.97);
  border-radius: 16px;
  padding: 14px 16px 10px 16px;
  box-shadow: 0 10px 30px rgba(0, 0, 0, 0.35);
}
.card-text { color: #2b2140; font-size: 15px; font-weight: 500; }
.card.error { background-color: rgba(255, 236, 239, 0.97); border-left: 4px solid #e11d48; }
.card.confirm { border-left: 4px solid #f59e0b; }
.card.confirm.high { border-left: 4px solid #e11d48; }
button.card-btn, button.yes, button.no {
  border-radius: 10px; padding: 2px 12px; border: none; box-shadow: none;
  background-image: none; text-shadow: none; min-height: 24px; font-weight: 600;
}
button.card-btn { background-color: rgba(20, 19, 28, 0.06); color: #3b3a48; }
button.card-btn:hover { background-color: rgba(20, 19, 28, 0.14); }
button.yes { background-color: #10b981; color: white; }
button.yes:hover { background-color: #34d399; }
.high button.yes { background-color: #e11d48; }
button.no { background-color: rgba(20, 19, 28, 0.08); color: #14131c; }
button.no:hover { background-color: rgba(20, 19, 28, 0.16); }
"""


def _hex(c: str) -> tuple[float, float, float]:
    c = c.lstrip("#")
    return tuple(int(c[i:i + 2], 16) / 255 for i in (0, 2, 4))  # type: ignore[return-value]


def _ellipsize(text: str, n: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1] + "…"


# ---------------------------------------------------------------------------
# Networking (background threads; results marshalled with GLib.idle_add)
# ---------------------------------------------------------------------------


class EventStream(threading.Thread):
    """Minimal SSE client with reconnect."""

    def __init__(self, base_url: str, token: str | None, on_event, on_status) -> None:
        super().__init__(daemon=True)
        self.base = urllib.parse.urlparse(base_url)
        self.token = token
        self.on_event = on_event
        self.on_status = on_status
        self.stop = False

    def _path(self, p: str) -> str:
        return p + ("?token=" + urllib.parse.quote(self.token) if self.token else "")

    def run(self) -> None:
        backoff = 0.5
        while not self.stop:
            conn = None
            try:
                cls = http.client.HTTPSConnection if self.base.scheme == "https" else http.client.HTTPConnection
                conn = cls(self.base.hostname, self.base.port or (443 if self.base.scheme == "https" else 80), timeout=40)
                conn.request("GET", self._path("/events"), headers={"Accept": "text/event-stream"})
                resp = conn.getresponse()
                if resp.status != 200:
                    raise OSError(f"HTTP {resp.status}")
                GLib.idle_add(self.on_status, True)
                backoff = 0.5
                buf: list[str] = []
                while not self.stop:
                    raw = resp.readline()
                    if not raw:
                        break
                    line = raw.decode("utf-8", "replace").rstrip("\r\n")
                    if line.startswith("data:"):
                        buf.append(line[5:].lstrip())
                    elif line == "" and buf:
                        try:
                            GLib.idle_add(self.on_event, json.loads("\n".join(buf)))
                        except json.JSONDecodeError:
                            pass
                        buf = []
            except Exception:  # noqa: BLE001
                pass
            finally:
                if conn is not None:
                    conn.close()
            GLib.idle_add(self.on_status, False)
            time.sleep(backoff)
            backoff = min(backoff * 2, 5.0)


def post(base_url: str, token: str | None, path: str, body: dict) -> None:
    def go() -> None:
        url = base_url.rstrip("/") + path + ("?token=" + urllib.parse.quote(token) if token else "")
        req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST")
        try:
            urllib.request.urlopen(req, timeout=5).read()
        except Exception:  # noqa: BLE001
            pass

    threading.Thread(target=go, daemon=True).start()


# ---------------------------------------------------------------------------
# Window
# ---------------------------------------------------------------------------


class Card(Gtk.EventBox):
    """A readable card under the pill: a reply, a notice, an error or a question."""

    def __init__(self, owner: "Pill", kind: str, text: str, ttl_s: float) -> None:
        super().__init__()
        self.owner = owner
        self.kind = kind
        self.ttl_s = ttl_s
        self.fade_timer = 0
        self.set_visible_window(False)
        self.add_events(Gdk.EventMask.ENTER_NOTIFY_MASK | Gdk.EventMask.LEAVE_NOTIFY_MASK)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.get_style_context().add_class("card")
        box.get_style_context().add_class(kind)
        box.set_size_request(owner.args.width, -1)
        self.text_lbl = Gtk.Label(label=text, xalign=0)
        self.text_lbl.get_style_context().add_class("card-text")
        self.text_lbl.set_line_wrap(True)
        self.text_lbl.set_max_width_chars(60)
        box.pack_start(self.text_lbl, False, False, 0)
        self.actions = Gtk.Box(spacing=6, halign=Gtk.Align.END)
        box.pack_start(self.actions, False, False, 0)
        if kind != "confirm":
            self.add_button("Copy", "card-btn", self.copy)
            self.add_button("✕", "card-btn", lambda: owner.remove_card(self))
        self.add(box)
        self.connect("enter-notify-event", lambda *_: self.pause_fade())
        self.connect("leave-notify-event", self.on_leave)
        self.show_all()
        self.start_fade()

    def add_button(self, label: str, css: str, action) -> None:
        button = Gtk.Button(label=label)
        button.get_style_context().add_class(css)
        button.connect("clicked", lambda *_: action())
        self.actions.pack_start(button, False, False, 0)
        button.show()

    def set_text(self, text: str) -> None:
        self.text_lbl.set_text(text)

    def copy(self) -> None:
        copy_text(self.text_lbl.get_text())

    def start_fade(self) -> None:
        self.pause_fade()
        if self.ttl_s > 0:
            self.fade_timer = GLib.timeout_add(int(self.ttl_s * 1000), self.expire)

    def pause_fade(self) -> None:
        if self.fade_timer:
            GLib.source_remove(self.fade_timer)
            self.fade_timer = 0

    def on_leave(self, _w, ev) -> bool:
        if ev.detail != Gdk.NotifyType.INFERIOR:
            self.start_fade()
        return False

    def expire(self) -> bool:
        self.fade_timer = 0
        self.owner.remove_card(self)
        return False


def copy_text(text: str) -> None:
    if shutil.which("wl-copy"):
        threading.Thread(target=lambda: subprocess.run(["wl-copy"], input=text.encode(), check=False), daemon=True).start()
        return
    clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
    clipboard.set_text(text, -1)
    clipboard.store()


class Pill(Gtk.Window):
    """The floating pill: orb, status, text box and stop button, with cards below it."""

    MAX_CARDS = 3
    PILL_HOLD_MS = 6000
    COLLAPSE_MS = 700
    DRAG_THRESHOLD = 4

    def __init__(self, args: argparse.Namespace) -> None:
        super().__init__(title="Incanta")
        self.args = args
        self.size = args.size
        self.state = "offline"
        self.connected = False
        self.cols = [list(c) for c in STATES["offline"][0]]
        self.level = 0.0
        self.target_level = 0.0
        self.t0 = time.monotonic()
        self.pill_text = ""
        self.pill_timer = 0
        self.collapse_timer = 0
        self.reply_text = ""
        self.reply_card: Card | None = None
        self.confirm_card: Card | None = None
        self.confirm_id: str | None = None
        self.history: list[str] = []
        self.history_pos = 0
        self.drag: list[float] | None = None
        self.placement: Placement | None = None
        self.monitor = None
        self._margins: tuple[int, int] | None = None
        self.layer = GtkLayerShell is not None and not args.no_layer_shell and GtkLayerShell.is_supported()

        self.set_decorated(False)
        self.set_app_paintable(True)
        self.set_resizable(False)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        screen = self.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None:
            self.set_visual(visual)
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        if self.layer:
            GtkLayerShell.init_for_window(self)
            GtkLayerShell.set_namespace(self, "incanta-pill")
            GtkLayerShell.set_layer(self, GtkLayerShell.Layer.OVERLAY)
            GtkLayerShell.set_exclusive_zone(self, 0)  # stay clear of bars that reserve space
            GtkLayerShell.set_anchor(self, GtkLayerShell.Edge.TOP, True)
            GtkLayerShell.set_anchor(self, GtkLayerShell.Edge.LEFT, True)
            self.set_keyboard("NONE")
        else:
            self.set_keep_above(True)
            self.set_type_hint(Gdk.WindowTypeHint.UTILITY)
            self.stick()

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        root.get_style_context().add_class("root")
        self.add(root)

        self.pill_box = Gtk.EventBox()
        self.pill_box.set_visible_window(False)
        self.pill_box.set_halign(Gtk.Align.CENTER)
        self.pill_box.add_events(Gdk.EventMask.ENTER_NOTIFY_MASK | Gdk.EventMask.LEAVE_NOTIFY_MASK
                                 | Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
                                 | Gdk.EventMask.POINTER_MOTION_MASK)
        self.row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.row.set_halign(Gtk.Align.CENTER)
        self.orb = Gtk.DrawingArea()
        self.orb.set_halign(Gtk.Align.CENTER)
        pad = int(self.size * 0.5)
        self.orb.set_size_request(self.size + pad, self.size + pad)
        self.orb.connect("draw", self.on_draw_orb)
        self.label = Gtk.Label(label="", xalign=0)
        self.label.get_style_context().add_class("status-label")
        self.label.set_ellipsize(Pango.EllipsizeMode.END)
        self.label.set_max_width_chars(46)
        self.entry = Gtk.Entry()
        self.entry.get_style_context().add_class("ask")
        self.entry.set_halign(Gtk.Align.CENTER)
        self.entry.set_placeholder_text("✦ ask me anything…")
        self.entry.set_width_chars(22)
        self.entry.connect("activate", self.on_submit)
        self.entry.connect("key-press-event", self.on_entry_key)
        self.entry.connect("focus-out-event", lambda *_: self.schedule_collapse() or False)
        self.stop_btn = Gtk.Button(label="■")
        self.stop_btn.get_style_context().add_class("stop")
        self.stop_btn.set_tooltip_text("Stop")
        self.stop_btn.connect("clicked", lambda *_: self.interrupt())
        self.stop_btn.set_valign(Gtk.Align.CENTER)
        self.status = Gtk.Box(spacing=8)
        self.status.get_style_context().add_class("status")
        self.status.set_halign(Gtk.Align.CENTER)
        self.status.pack_start(self.label, False, False, 0)
        self.status.pack_start(self.stop_btn, False, False, 0)
        self.ask_ring = Gtk.Box()
        self.ask_ring.get_style_context().add_class("ask-ring")
        self.ask_ring.set_halign(Gtk.Align.CENTER)
        self.ask_ring.add(self.entry)
        self.entry.connect("show", lambda *_: self.ask_ring.show())
        self.entry.connect("hide", lambda *_: self.ask_ring.hide())
        for widget in (self.orb, self.status, self.ask_ring):
            self.row.pack_start(widget, False, False, 0)
        self.pill_box.add(self.row)
        # Hover events are not passed from a child widget to its parent, so each
        # part of the pill that has its own window listens for them itself.
        self.orb.add_events(Gdk.EventMask.ENTER_NOTIFY_MASK | Gdk.EventMask.LEAVE_NOTIFY_MASK
                            | Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
                            | Gdk.EventMask.POINTER_MOTION_MASK)
        for widget in (self.pill_box, self.orb, self.entry, self.stop_btn):
            widget.connect("enter-notify-event", self.on_enter)
            widget.connect("leave-notify-event", self.on_leave)
        for widget in (self.pill_box, self.orb):
            widget.connect("button-press-event", self.on_press)
            widget.connect("motion-notify-event", self.on_motion)
            widget.connect("button-release-event", self.on_release)
        root.pack_start(self.pill_box, False, False, 0)

        self.cards = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.cards.set_halign(Gtk.Align.CENTER)
        root.pack_start(self.cards, False, False, 0)

        self.connect("draw", self.on_draw_bg)
        self.connect("size-allocate", lambda *_: self.reposition())
        self.connect("map", lambda *_: self.update_input_region())
        self.connect("destroy", Gtk.main_quit)
        self.show_all()
        self.entry.hide()
        self.ask_ring.hide()
        self.set_state("offline")
        self.pin_monitor()
        display = Gdk.Display.get_default()
        display.connect("monitor-added", lambda *_: GLib.idle_add(self.pin_monitor))
        display.connect("monitor-removed", lambda *_: GLib.idle_add(self.pin_monitor))
        self.tick_id = GLib.timeout_add(33, self.tick)

    # -- placement -----------------------------------------------------
    def pin_monitor(self) -> bool:
        """Put the pill on the monitor it was last dragged on, or the first one if that is unplugged."""
        display = Gdk.Display.get_default()
        monitors = [display.get_monitor(i) for i in range(display.get_n_monitors())]
        if not monitors:
            return False
        saved = self.placement.monitor if self.placement else load_placement(0).monitor
        monitor = monitors[pick_monitor(saved, [monitor_name(m) for m in monitors])]
        if monitor is self.monitor:
            return False
        self.monitor = monitor
        if self.placement is None:
            self.placement = load_placement(monitor.get_geometry().width)
        if self.layer:
            GtkLayerShell.set_monitor(self, monitor)
        self._margins = None
        self.reposition()
        return False

    def screen_size(self) -> tuple[int, int]:
        geo = self.monitor.get_geometry()
        return geo.width, geo.height

    def reposition(self) -> bool:
        if self.monitor is None or self.placement is None:
            return False
        screen_w, screen_h = self.screen_size()
        width, height = self.get_size()
        margins = self.placement.margins(width, height, screen_w, screen_h)
        if margins != self._margins:
            self._margins = margins
            if self.layer:
                GtkLayerShell.set_margin(self, GtkLayerShell.Edge.LEFT, margins[0])
                GtkLayerShell.set_margin(self, GtkLayerShell.Edge.TOP, margins[1])
            else:
                self.move(*margins)
        self.update_input_region()
        return False

    def update_input_region(self) -> None:
        gdkwin = self.get_window()
        if gdkwin is None:
            return
        rects = [self.pill_box.get_allocation()] + [card.get_allocation() for card in self.cards.get_children()]
        region = cairo.Region([cairo.RectangleInt(r.x, r.y, max(1, r.width), max(1, r.height)) for r in rects])
        gdkwin.input_shape_combine_region(region, 0, 0)
        self.queue_draw()  # Wayland sends the new input region with the next frame

    def set_keyboard(self, mode: str) -> None:
        if not self.layer:
            return
        if hasattr(GtkLayerShell, "set_keyboard_mode"):
            GtkLayerShell.set_keyboard_mode(self, getattr(GtkLayerShell.KeyboardMode, mode))
        else:
            GtkLayerShell.set_keyboard_interactivity(self, mode != "NONE")

    # -- dragging and hover ----------------------------------------------
    def on_press(self, _w, ev) -> bool:
        if ev.button == 1:
            self.drag = [ev.x, ev.y, 0.0]
            return True
        return False

    def on_motion(self, _w, ev) -> bool:
        if self.drag is None or self.placement is None:
            return False
        dx, dy = ev.x - self.drag[0], ev.y - self.drag[1]
        if not self.drag[2]:
            if abs(dx) < self.DRAG_THRESHOLD and abs(dy) < self.DRAG_THRESHOLD:
                return False
            self.drag[2] = 1.0
            self.cancel_collapse()
            # Hiding the text box would shrink the window, and the compositor then ends the drag.
            self.ask_ring.set_opacity(0.0)
        self.placement = self.placement.moved(dx, dy)
        self.reposition()
        return True

    def on_release(self, _w, ev) -> bool:
        drag, self.drag = self.drag, None
        if drag is None or ev.button != 1:
            return False
        if drag[2]:
            self.ask_ring.set_opacity(1.0)
            if not self.entry.get_text():
                self.close_input()
        if drag[2] and self.placement is not None:
            self.placement = self.placement.on_monitor(monitor_name(self.monitor))
            save_placement(self.placement)
            return True
        if not self.entry.get_visible():
            self.open_input(grab=True)
        return True

    def on_enter(self, _w, _ev) -> bool:
        self.cancel_collapse()
        if self.drag is None and not self.entry.get_visible():
            self.open_input(grab=False)
        return False

    def on_leave(self, _w, ev) -> bool:
        if ev.detail != Gdk.NotifyType.INFERIOR and self.drag is None:
            self.schedule_collapse()
        return False

    def schedule_collapse(self) -> None:
        self.cancel_collapse()
        self.collapse_timer = GLib.timeout_add(self.COLLAPSE_MS, self.collapse_if_unused)

    def cancel_collapse(self) -> None:
        if self.collapse_timer:
            GLib.source_remove(self.collapse_timer)
            self.collapse_timer = 0

    def collapse_if_unused(self) -> bool:
        self.collapse_timer = 0
        if not self.entry.get_text() and not self.entry.has_focus():
            self.close_input()
        return False

    # -- text box --------------------------------------------------------
    def open_input(self, grab: bool) -> None:
        self.entry.show()
        self.set_keyboard("EXCLUSIVE" if grab else "ON_DEMAND")
        if grab:
            self.present()
            self.entry.grab_focus()
        self.refresh()

    def close_input(self) -> None:
        self.entry.set_text("")
        self.entry.hide()
        self.history_pos = len(self.history)
        self.set_keyboard("NONE")
        self.refresh()

    def on_submit(self, _entry) -> None:
        text = self.entry.get_text().strip()
        if not text:
            return
        self.history.append(text)
        self.send("/api/say", {"text": text})
        self.close_input()
        self.show_in_pill(f"“{_ellipsize(text, 60)}”")

    def on_entry_key(self, _entry, ev) -> bool:
        key = Gdk.keyval_name(ev.keyval)
        if key == "Escape":
            self.close_input()
            return True
        if key in ("Up", "Down") and self.history:
            step = -1 if key == "Up" else 1
            self.history_pos = max(0, min(len(self.history), self.history_pos + step))
            text = self.history[self.history_pos] if self.history_pos < len(self.history) else ""
            self.entry.set_text(text)
            self.entry.set_position(-1)
            return True
        return False

    def send(self, path: str, body: dict) -> None:
        if not self.args.demo:  # the demo must never act on a running Incanta
            post(self.args.url, self.args.token, path, body)

    def interrupt(self) -> None:
        self.send("/api/interrupt", {})

    # -- pill text and state ---------------------------------------------
    def show_in_pill(self, text: str, hold: bool = False) -> None:
        if self.pill_timer:
            GLib.source_remove(self.pill_timer)
            self.pill_timer = 0
        self.pill_text = text
        if hold:
            self.pill_timer = GLib.timeout_add(self.PILL_HOLD_MS, self.clear_pill_text)
        self.refresh()

    def clear_pill_text(self) -> bool:
        self.pill_timer = 0
        self.pill_text = ""
        self.refresh()
        return False

    def refresh(self) -> None:
        typing = self.entry.get_visible()
        text = self.pill_text or label_for(self.state)
        self.label.set_text(text)
        self.label.set_visible(bool(text) and not (typing and not is_busy(self.state)))
        self.stop_btn.set_visible(is_busy(self.state))
        self.status.set_visible(self.label.get_visible() or self.stop_btn.get_visible())
        with_stop = self.status.get_style_context()
        (with_stop.add_class if self.stop_btn.get_visible() else with_stop.remove_class)("with-stop")
        self.resize(1, 1)
        self.orb.queue_draw()

    def set_state(self, state: str) -> None:
        self.state = state if state in STATES else "idle"
        if self.state == "listening":
            self.reply_text = ""
            self.reply_card = None
            self.show_in_pill("")
        self.refresh()

    def on_status(self, ok: bool) -> bool:
        if ok != self.connected:
            self.connected = ok
            self.set_state("idle" if ok else "offline")
        return False

    # -- cards -------------------------------------------------------------
    def add_card(self, kind: str, text: str, ttl_s: float | None = None) -> Card:
        card = Card(self, kind, text, self.args.card_seconds if ttl_s is None else ttl_s)
        self.cards.pack_start(card, False, False, 0)
        removable = [c for c in self.cards.get_children() if c is not self.confirm_card]
        while len(self.cards.get_children()) > self.MAX_CARDS and removable:
            self.remove_card(removable.pop(0))
        self.update_input_region()
        return card

    def remove_card(self, card: Card) -> None:
        card.pause_fade()
        if card is self.reply_card:
            self.reply_card = None
        if card is self.confirm_card:
            self.confirm_card = None
        if card.get_parent() is self.cards:
            self.cards.remove(card)
        card.destroy()
        self.resize(1, 1)
        self.update_input_region()

    def show_reply(self, final: bool) -> None:
        text = self.reply_text.strip()
        if not text:
            return
        if self.reply_card is None and fits_in_pill(text):
            self.show_in_pill(text, hold=final)
            return
        if self.reply_card is None:
            self.reply_card = self.add_card("reply", text, ttl_s=0)
            self.show_in_pill("")
        else:
            self.reply_card.set_text(text)
        if final:
            self.reply_card.ttl_s = self.args.card_seconds
            self.reply_card.start_fade()

    def show_confirm(self, ev: dict) -> None:
        if self.confirm_card is not None:
            self.remove_card(self.confirm_card)
        self.confirm_id = str(ev.get("id", "?"))
        risk = max(0, min(3, int(ev.get("risk", 2) or 0)))
        prompt = _ellipsize(ev.get("prompt", ""), 400)
        card = self.add_card("confirm", f"Allow? ({RISK[risk]} risk)\n{prompt}", ttl_s=0)
        if risk >= 3:
            card.get_child().get_style_context().add_class("high")
        card.add_button("No", "no", lambda: self.answer(False))
        card.add_button("Yes", "yes", lambda: self.answer(True))
        self.confirm_card = card

    def hide_confirm(self) -> None:
        self.confirm_id = None
        if self.confirm_card is not None:
            self.remove_card(self.confirm_card)

    def answer(self, approved: bool) -> None:
        self.send("/api/confirm", {"approved": approved, "id": self.confirm_id})
        self.hide_confirm()

    # -- events ------------------------------------------------------------
    def on_event(self, ev: dict) -> bool:
        kind = ev.get("kind")
        if kind == "hello":
            self.set_state(ev.get("state") or "idle")
            if ev.get("pending_confirm"):
                self.show_confirm(ev["pending_confirm"])
        elif kind == "state":
            self.set_state(str(ev.get("state", "idle")))
        elif kind == "wake":
            self.set_state("listening")
            self.target_level = 1.0
        elif kind == "level":
            try:
                self.target_level = max(self.target_level, float(ev.get("level", 0)))
            except (TypeError, ValueError):
                pass
        elif kind == "transcript":
            text = _ellipsize(ev.get("text", ""), 60)
            if text:
                self.show_in_pill(f"“{text}”" if ev.get("final") else text)
        elif kind == "tool_call":
            self.show_in_pill(f"Working · {ev.get('name', '')}")
        elif kind == "reply":
            text = str(ev.get("text", ""))
            if ev.get("progress"):
                self.reply_text = text
            elif ev.get("final"):
                self.reply_text = text or self.reply_text
            else:
                self.reply_text += text
            self.show_reply(final=bool(ev.get("final")))
        elif kind == "confirm":
            self.show_confirm(ev)
        elif kind == "confirm_result":
            self.hide_confirm()
        elif kind == "notify":
            self.add_card("notify", f"{ev.get('title', '')}: {ev.get('body', '')}".strip(": "))
        elif kind == "error":
            self.add_card("error", str(ev.get("message", "Something went wrong")))
        elif kind == "ui" and ev.get("action") == "open_input":
            self.open_input(grab=True)
        return False

    # -- drawing -------------------------------------------------------
    def tick(self) -> bool:
        target = STATES[self.state][0]
        for i in range(3):
            for j in range(3):
                self.cols[i][j] += (target[i][j] - self.cols[i][j]) * 0.08
        self.level += (self.target_level - self.level) * 0.2
        self.target_level *= 0.9
        self.orb.queue_draw()
        return True

    def on_draw_bg(self, _w, cr) -> bool:
        cr.set_source_rgba(0, 0, 0, 0)
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        return False

    def on_draw_orb(self, widget, cr) -> bool:
        w, h = widget.get_allocated_width(), widget.get_allocated_height()
        t = time.monotonic() - self.t0
        state = self.state
        speed = STATES[state][1]
        c0, c1, c2 = self.cols
        R = self.size / 2
        X, Y = w / 2, h / 2
        idle = state in ("idle", "offline")
        alpha = self.args.idle_opacity if idle and self.confirm_id is None else 1.0
        if state == "speaking":
            self.target_level = max(self.target_level, 0.3 + 0.35 * abs(math.sin(t * 7.3) * math.sin(t * 3.1)))
        if state == "listening" and self.level < 0.15:
            self.target_level = max(self.target_level, 0.15 + 0.1 * abs(math.sin(t * 2.0)))
        breathe = 1 + 0.04 * math.sin(t * speed * 1.6) + self.level * 0.10

        # glow
        g = cairo.RadialGradient(X, Y, R * 0.4, X, Y, min(w, h) / 2)
        g.add_color_stop_rgba(0, *c0, 0.50 * alpha)
        g.add_color_stop_rgba(0.6, *c1, 0.12 * alpha)
        g.add_color_stop_rgba(1, *c1, 0)
        cr.set_source(g)
        cr.paint()

        # thinking / acting: orbiting arcs
        if state in ("thinking", "acting"):
            n = 3 if state == "thinking" else 5
            cr.set_line_width(2.5)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            for i in range(n):
                a = t * (2.4 if state == "thinking" else 1.5) + i * 2 * math.pi / n
                cr.set_source_rgba(*self.cols[i % 3], 0.9)
                cr.arc(X, Y, R * 1.25, a, a + math.pi / (n * 1.5))
                cr.stroke()

        # blob
        pts = 64
        for i in range(pts + 1):
            a = i / pts * 2 * math.pi
            wob = 0.035 * math.sin(a * 3 + t * speed) + 0.02 * math.sin(a * 5 - t * speed * 1.3)
            if state in ("listening", "speaking"):
                wob += 0.06 * (self.level + 0.1) * math.sin(a * 8 + t * 9)
            r = R * breathe * (1 + wob)
            x, y = X + math.cos(a) * r, Y + math.sin(a) * r
            (cr.line_to if i else cr.move_to)(x, y)
        cr.close_path()
        body = cairo.RadialGradient(X - R * 0.35, Y - R * 0.4, R * 0.05, X, Y, R * 1.15)
        body.add_color_stop_rgba(0, 1, 1, 1, 0.95 * alpha)
        body.add_color_stop_rgba(0.2, *[v + (1 - v) * 0.35 for v in c0], alpha)
        body.add_color_stop_rgba(0.62, *c1, alpha)
        body.add_color_stop_rgba(1, *c2, alpha)
        cr.set_source(body)
        cr.fill_preserve()
        cr.save()
        cr.clip()
        for i in range(2):
            a = t * speed * (0.5 + i * 0.25) + i * 2.1
            sx, sy = X + math.cos(a) * R * 0.45, Y + math.sin(a * 1.3) * R * 0.45
            s = cairo.RadialGradient(sx, sy, 0, sx, sy, R * 0.8)
            col = self.cols[(i + 1) % 3]
            s.add_color_stop_rgba(0, *col, 0.45 * alpha)
            s.add_color_stop_rgba(1, *col, 0)
            cr.set_source(s)
            cr.paint()
        cr.restore()

        # waveform bars inside the orb while listening
        if state == "listening":
            bars = 7
            bw = R * 0.12
            for i in range(bars):
                k = math.sin(t * 10 + i * 0.9) * 0.5 + 0.5
                bh = R * (0.18 + 0.75 * (self.level + 0.1) * k * (1 - abs(i - bars // 2) / bars))
                x = X + (i - bars // 2) * bw * 1.7 - bw / 2
                _rounded(cr, x, Y - bh / 2, bw, bh, bw / 2)
                cr.set_source_rgba(1, 1, 1, 0.85)
                cr.fill()
        return False


def monitor_name(monitor) -> str:
    return f"{monitor.get_manufacturer() or ''} {monitor.get_model() or ''}".strip()


# ---------------------------------------------------------------------------
# Companion cursor (one full-screen click-through layer per monitor)
# ---------------------------------------------------------------------------

INK_COL = (0.98, 0.80, 0.08)
ARROW_COL = (0.93, 0.29, 0.60)


def gdk_monitors() -> list[tuple[Monitor, object]]:
    display = Gdk.Display.get_default()
    out = []
    for i in range(display.get_n_monitors()):
        gm = display.get_monitor(i)
        g = gm.get_geometry()  # logical px, same space as the compositor layout
        name = gm.get_model() or f"monitor-{i}"
        out.append((Monitor(f"{name}#{i}", g.x, g.y, g.width, g.height, float(gm.get_scale_factor())), gm))
    return out


class CompanionWindow(Gtk.Window):
    def __init__(self, layer: "CompanionLayer", monitor: Monitor, gdk_monitor) -> None:
        super().__init__(title="Incanta companion")
        self.layer = layer
        self.monitor = monitor
        self._region_key = None
        self.set_decorated(False)
        self.set_app_paintable(True)
        self.set_accept_focus(False)
        visual = self.get_screen().get_rgba_visual()
        if visual is not None:
            self.set_visual(visual)
        GtkLayerShell.init_for_window(self)
        GtkLayerShell.set_namespace(self, "incanta-companion")
        GtkLayerShell.set_layer(self, GtkLayerShell.Layer.OVERLAY)
        GtkLayerShell.set_monitor(self, gdk_monitor)
        GtkLayerShell.set_exclusive_zone(self, -1)
        for edge in (GtkLayerShell.Edge.TOP, GtkLayerShell.Edge.BOTTOM, GtkLayerShell.Edge.LEFT, GtkLayerShell.Edge.RIGHT):
            GtkLayerShell.set_anchor(self, edge, True)
        if hasattr(GtkLayerShell, "set_keyboard_mode"):
            GtkLayerShell.set_keyboard_mode(self, GtkLayerShell.KeyboardMode.NONE)
        else:
            GtkLayerShell.set_keyboard_interactivity(self, False)
        self.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        self.connect("draw", self.on_draw)
        self.connect("button-press-event", self.on_click)
        for signal in ("realize", "map", "size-allocate"):
            self.connect(signal, lambda *_: self.update_input_region(force=True))
        self.show_all()

    def update_input_region(self, force: bool = False) -> None:
        gdkwin = self.get_window()
        if gdkwin is None:
            return
        rects = self.layer.model.input_rects(self.monitor)
        if rects == self._region_key and not force:
            return
        self._region_key = rects
        region = cairo.Region([cairo.RectangleInt(*r) for r in rects]) if rects else cairo.Region()
        gdkwin.input_shape_combine_region(region, 0, 0)  # empty region = click-through
        self.queue_draw()  # Wayland sends the new input region with the next frame

    def on_click(self, _w, ev) -> bool:
        pill = self.layer.model.pill_layout(self.monitor)
        hit = pill.hit(ev.x, ev.y) if pill is not None else None
        if hit is not None:
            self.layer.answer(hit == "now")
        return True

    # -- drawing -------------------------------------------------------
    def on_draw(self, _w, cr) -> bool:
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        m, t = self.layer.model, time.monotonic()
        for ink in m.ink:
            self.draw_ink(cr, ink, t)
        if m.cursor_visible(t):
            cr.new_path()
            for x, y, a in m.trail_points(t):
                lx, ly = to_local(x, y, self.monitor)
                cr.set_source_rgba(*m.colour(), a)
                cr.arc(lx, ly, 4.5, 0, 2 * math.pi)
                cr.fill()
            pos = m.position(t)
            if pos is not None and self.monitor.contains(*pos):
                self.draw_cursor(cr, *to_local(*pos, self.monitor), t)
        pill = m.pill_layout(self.monitor)
        if pill is not None:
            self.draw_pill(cr, pill, t)
        return False

    def draw_cursor(self, cr, x: float, y: float, t: float) -> None:
        m = self.layer.model
        col = m.colour()
        cr.new_path()
        glow = cairo.RadialGradient(x + 6, y + 8, 2, x + 6, y + 8, 30)
        glow.add_color_stop_rgba(0, *col, 0.45)
        glow.add_color_stop_rgba(1, *col, 0)
        cr.set_source(glow)
        cr.arc(x + 6, y + 8, 30, 0, 2 * math.pi)
        cr.fill()
        if m.state == "listening":
            cr.set_source_rgba(*col, 0.8)
            cr.set_line_width(2)
            cr.arc(x, y, 14 + 16 * m.level, 0, 2 * math.pi)
            cr.stroke()
        elif m.state in ("thinking", "working"):
            a = t * (5 if m.state == "thinking" else 3)
            cr.set_source_rgba(*col, 0.9)
            cr.set_line_width(2.5)
            cr.arc(x + 6, y + 8, 20, a, a + 1.6)
            cr.stroke()
        # Arrow pointer, tip at (x, y).
        pts = [(0, 0), (0, 21), (5.5, 16), (9.5, 25), (13, 23.5), (9, 15), (16, 15)]
        cr.move_to(x, y)
        for px, py in pts[1:]:
            cr.line_to(x + px, y + py)
        cr.close_path()
        cr.set_source_rgb(*col)
        cr.fill_preserve()
        cr.set_source_rgba(1, 1, 1, 0.95)
        cr.set_line_width(1.6)
        cr.stroke()
        if m.state == "paused":
            cr.set_source_rgba(1, 1, 1, 0.95)
            cr.rectangle(x + 18, y + 2, 3, 10)
            cr.rectangle(x + 24, y + 2, 3, 10)
            cr.fill()
        if m.label:
            self.draw_label(cr, x + 20, y + 26, m.label, col)

    def draw_label(self, cr, x: float, y: float, text: str, col) -> None:
        cr.select_font_face("Rubik", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(12.5)
        ext = cr.text_extents(text)
        w, h = ext.x_advance + 18, 24
        x = min(x, self.monitor.width - w - 6)
        y = min(y, self.monitor.height - h - 6)
        _rounded(cr, x, y, w, h, 12)
        cr.set_source_rgba(0.06, 0.06, 0.10, 0.92)
        cr.fill_preserve()
        cr.set_source_rgba(*col, 0.9)
        cr.set_line_width(1.2)
        cr.stroke()
        cr.set_source_rgb(0.95, 0.95, 0.98)
        cr.move_to(x + 9, y + 16.5)
        cr.show_text(text)
        cr.new_path()  # show_text leaves a current point that the next arc would join

    def draw_ink(self, cr, ink: Ink, t: float) -> None:
        a, k = ink.alpha(t), ink.progress(t)
        if a <= 0:
            return
        cr.new_path()
        bx, by, bw, bh = ink.bounds()
        lx, ly = to_local(bx, by, self.monitor)
        if lx + bw < -50 or ly + bh < -50 or lx > self.monitor.width + 50 or ly > self.monitor.height + 50:
            return
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        if ink.op == "highlight":
            _rounded(cr, lx - 4, ly - 4, bw + 8, bh + 8, 8)
            cr.set_source_rgba(*INK_COL, 0.22 * a)
            cr.fill_preserve()
            cr.set_source_rgba(*INK_COL, 0.9 * a)
            cr.set_line_width(2.5)
            cr.stroke()
        elif ink.op == "circle":
            cx, cy = lx + bw / 2, ly + bh / 2
            cr.save()
            cr.translate(cx, cy)
            cr.scale(max(bw, 8) / 2 + 6, max(bh, 8) / 2 + 6)
            cr.arc(0, 0, 1, -math.pi / 2, -math.pi / 2 + 2 * math.pi * k)
            cr.restore()
            cr.set_source_rgba(*ARROW_COL, 0.95 * a)
            cr.set_line_width(4)
            cr.stroke()
        elif ink.op == "arrow":
            x0, y0 = to_local(ink.x, ink.y, self.monitor)
            x1, y1 = to_local(ink.x2, ink.y2, self.monitor)
            ex, ey = x0 + (x1 - x0) * k, y0 + (y1 - y0) * k
            cr.set_source_rgba(*ARROW_COL, 0.95 * a)
            cr.set_line_width(4.5)
            cr.move_to(x0, y0)
            cr.line_to(ex, ey)
            cr.stroke()
            ang = math.atan2(ey - y0, ex - x0)
            for side in (-1, 1):
                cr.move_to(ex, ey)
                cr.line_to(ex - 18 * math.cos(ang + side * 0.45), ey - 18 * math.sin(ang + side * 0.45))
            cr.stroke()
        elif ink.op == "point":
            px, py = to_local(ink.x, ink.y, self.monitor)
            pulse = (t - ink.t0) % 1.2 / 1.2
            cr.set_source_rgba(*ARROW_COL, (1 - pulse) * 0.8 * a)
            cr.set_line_width(3)
            cr.arc(px, py, 8 + 26 * pulse, 0, 2 * math.pi)
            cr.stroke()
            cr.set_source_rgba(*ARROW_COL, 0.95 * a)
            cr.arc(px, py, 6, 0, 2 * math.pi)
            cr.fill()
        if ink.label:
            self.draw_label(cr, lx, ly + bh + 10, ink.label, INK_COL if ink.op == "highlight" else ARROW_COL)

    def draw_pill(self, cr, pill, t: float) -> None:
        cd = self.layer.model.countdown
        left = cd.remaining(t)
        _rounded(cr, pill.x, pill.y, pill.w, pill.h, pill.h / 2)
        cr.set_source_rgba(0.06, 0.06, 0.10, 0.95)
        cr.fill_preserve()
        cr.set_source_rgba(0.96, 0.62, 0.04, 0.9)
        cr.set_line_width(1.5)
        cr.stroke()
        # Progress along the bottom edge.
        cr.set_source_rgba(0.96, 0.62, 0.04, 0.85)
        inner = pill.w - pill.h
        cr.rectangle(pill.x + pill.h / 2, pill.y + pill.h - 3, inner * cd.fraction_left(t), 2)
        cr.fill()
        cr.select_font_face("Rubik", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(13)
        text = f"{_ellipsize(cd.prompt, 26)} in {math.ceil(left)}…" if left > 0 else f"{_ellipsize(cd.prompt, 26)}…"
        cr.set_source_rgb(0.96, 0.96, 0.99)
        cr.move_to(pill.x + 18, pill.y + pill.h / 2 + 5)
        cr.show_text(text)
        cr.new_path()
        for (bx, by, bw, bh), label, fill in ((pill.cancel, "Cancel", (1, 1, 1, 0.12)), (pill.now, "Now", (0.06, 0.73, 0.51, 1))):
            _rounded(cr, bx, by, bw, bh, bh / 2)
            cr.set_source_rgba(*fill)
            cr.fill()
            cr.set_font_size(12)
            ext = cr.text_extents(label)
            cr.set_source_rgb(1, 1, 1)
            cr.move_to(bx + (bw - ext.x_advance) / 2, by + bh / 2 + 4)
            cr.show_text(label)
            cr.new_path()


class CompanionLayer:
    """Owns the model and one window per monitor; redraws only while something moves."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.windows: list[CompanionWindow] = []
        self.model = CompanionModel()
        self._was_animating = False
        self.build()
        display = Gdk.Display.get_default()
        display.connect("monitor-added", lambda *_: self.build())
        display.connect("monitor-removed", lambda *_: GLib.idle_add(self.build))
        GLib.timeout_add(16, self.tick)

    def build(self) -> bool:
        for w in self.windows:
            w.destroy()
        mons = gdk_monitors()
        self.model.monitors = [m for m, _ in mons]
        self.windows = [CompanionWindow(self, m, gm) for m, gm in mons]
        return False

    def on_event(self, ev: dict) -> None:
        if self.model.apply(ev, time.monotonic()):
            self.redraw()

    def send(self, path: str, body: dict) -> None:
        if not self.args.demo:  # the demo must never act on a running Incanta
            post(self.args.url, self.args.token, path, body)

    def answer(self, approved: bool) -> None:
        body: dict = {"approved": approved, "how": "now" if approved else "cancel"}
        if self.model.countdown is not None and self.model.countdown.id:
            body["id"] = self.model.countdown.id  # answer this countdown, not whatever is oldest
        self.send("/api/confirm", body)
        self.model.countdown = None
        self.redraw()

    def redraw(self) -> None:
        for w in self.windows:
            w.update_input_region()
            w.queue_draw()

    def tick(self) -> bool:
        t = time.monotonic()
        had_pill = self.model.countdown is not None
        self.model.tick(t)
        animating = self.model.animating(t) or self.model.cursor_visible(t)
        if animating or self._was_animating or had_pill != (self.model.countdown is not None):
            self.redraw()
        self._was_animating = animating
        return True


def _rounded(cr, x: float, y: float, w: float, h: float, r: float) -> None:
    r = min(r, w / 2, h / 2)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 1.5 * math.pi)
    cr.close_path()


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Incanta floating pill")
    p.add_argument("--url", default="http://127.0.0.1:7777")
    p.add_argument("--token", default=None)
    p.add_argument("--size", type=int, default=56, help="orb diameter in px")
    p.add_argument("--width", type=int, default=460, help="card width in px")
    p.add_argument("--idle-opacity", type=float, default=0.55)
    p.add_argument("--card-seconds", type=float, default=12.0, help="how long a card stays; 0 = until closed")
    p.add_argument("--no-layer-shell", action="store_true")
    p.add_argument("--demo", action="store_true", help="cycle through states without a server")
    p.add_argument("--no-companion", action="store_true", help="no companion cursor, ink or countdown pill")
    return p.parse_args(argv)


def run_demo(win: Pill) -> None:
    script = [
        (0.3, {"kind": "state", "state": "listening"}),
        (0.4, {"kind": "transcript", "text": "turn the volume down to thirty", "final": False}),
        (1.2, {"kind": "transcript", "text": "turn the volume down to thirty percent", "final": True}),
        (1.3, {"kind": "state", "state": "acting"}),
        (1.4, {"kind": "tool_call", "name": "set_volume", "args": {"percent": 30}, "risk": 1}),
        (1.8, {"kind": "tool_result", "name": "set_volume", "ok": True}),
        (1.9, {"kind": "state", "state": "speaking"}),
        (2.0, {"kind": "reply", "text": "Volume is 30%.", "final": True}),
        (2.2, {"kind": "reply", "text": "Leah suggests a manageable Oregon Coast Trail section. Most June weekends work; "
                                        "she asks if you're in.", "final": True}),
        (2.3, {"kind": "error", "message": "Could not reach the model: the request timed out."}),
        (2.6, {"kind": "companion_move", "x": 640, "y": 420, "label": "Downloads"}),
        (3.4, {"kind": "ink", "op": "circle", "x": 900, "y": 420, "r": 40, "label": "this one"}),
        (4.0, {"kind": "ink", "op": "arrow", "x": 640, "y": 600, "x2": 880, "y2": 450}),
        (4.6, {"kind": "confirm_countdown", "id": "c0", "prompt": "Demo: pressing Send", "seconds": 3}),
        (8.2, {"kind": "ink", "op": "clear"}),
        (8.4, {"kind": "confirm", "id": "c1", "prompt": "Demo question: empty the trash?", "risk": 3}),
    ]
    win.on_status(True)
    for delay, ev in script:
        GLib.timeout_add(int(delay * 1000), lambda e=ev: win.on_event(e) and False)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    win = Pill(args)
    companion = None
    if not args.no_companion and not args.no_layer_shell and GtkLayerShell is not None and GtkLayerShell.is_supported():
        companion = CompanionLayer(args)
        orb_event = win.on_event

        def on_event(ev: dict) -> bool:
            companion.on_event(ev)
            return orb_event(ev)

        win.on_event = on_event
    if args.demo:
        run_demo(win)
    else:
        EventStream(args.url, args.token, win.on_event, win.on_status).start()
    try:
        Gtk.main()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
