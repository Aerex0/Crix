#!/usr/bin/env python3
"""Incanta overlay orb: a tiny floating indicator for the desktop.

Runs under the *system* Python (needs PyGObject + GTK 3, optionally
gtk-layer-shell), not inside Incanta's venv. Uses only the stdlib and gi.

It follows the Incanta server's ``/events`` Server-Sent-Events stream and shows:
  * a cairo-drawn orb whose colour and motion follow the state
    (idle / listening / thinking / acting / speaking / error),
  * a waveform while listening, the live transcript, the current tool step
    and the reply,
  * a confirm card with Yes / No when Incanta asks for permission.

The window is click-through while idle. On wlroots/Hyprland/KDE it is a
layer-shell overlay pinned to a corner; elsewhere it falls back to an
undecorated keep-above window.

    /usr/bin/python3 overlay_app.py --url http://127.0.0.1:7777 --corner top-right
"""

from __future__ import annotations

import argparse
import http.client
import json
import math
import sys
import threading
import time
import urllib.parse
import urllib.request

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

try:
    gi.require_version("GtkLayerShell", "0.1")
    from gi.repository import GtkLayerShell  # noqa: E402
except (ValueError, ImportError):  # pragma: no cover - depends on the system
    GtkLayerShell = None

import cairo  # noqa: E402  (pycairo ships with PyGObject)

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
.bubble {
  background-color: rgb(14, 14, 24);
  border: 1px solid rgba(255, 255, 255, 0.09);
  border-radius: 18px;
  padding: 10px 14px 11px 14px;
  box-shadow: 0 8px 28px rgba(0, 0, 0, 0.45);
}
.bubble.confirm { border-color: rgba(245, 158, 11, 0.7); }
.bubble.confirm.high { border-color: rgba(244, 63, 94, 0.85); background-color: rgb(30, 10, 18); }
.state { font-size: 10px; font-weight: 800; letter-spacing: 2px; }
.said { color: #ecebf5; font-size: 13px; }
.said.partial { color: #a9a8bd; }
.step { color: #fbbf24; font-family: monospace; font-size: 11px; }
.reply { color: #d9d8e6; font-size: 12.5px; }
.prompt { color: #ffffff; font-family: monospace; font-size: 12px;
  background-color: #07070d; border-radius: 8px; padding: 6px 8px; }
button.yes, button.no {
  border-radius: 10px; padding: 4px 16px; font-weight: 700; border: none; box-shadow: none;
  background-image: none; text-shadow: none; min-height: 26px;
}
button.yes { background-color: #10b981; color: white; }
button.yes:hover { background-color: #34d399; }
.high button.yes { background-color: #e11d48; }
.high button.yes:hover { background-color: #f43f5e; }
button.no { background-color: rgba(255, 255, 255, 0.10); color: #ecebf5; }
button.no:hover { background-color: rgba(255, 255, 255, 0.18); }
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


class Overlay(Gtk.Window):
    def __init__(self, args: argparse.Namespace) -> None:
        super().__init__(title="Incanta overlay")
        self.args = args
        self.size = args.size
        self.state = "offline"
        self.connected = False
        self.cols = [list(c) for c in STATES["offline"][0]]
        self.level = 0.0
        self.target_level = 0.0
        self.t0 = time.monotonic()
        self.confirm_id: str | None = None
        self.reply_text = ""
        self.hide_timer = 0
        self.layer = False

        self.set_decorated(False)
        self.set_app_paintable(True)
        self.set_resizable(False)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_accept_focus(False)
        screen = self.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None:
            self.set_visual(visual)
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        corner = args.corner
        right = "right" in corner
        bottom = corner.startswith("bottom")

        if GtkLayerShell is not None and not args.no_layer_shell and GtkLayerShell.is_supported():
            self.layer = True
            GtkLayerShell.init_for_window(self)
            GtkLayerShell.set_namespace(self, "incanta-overlay")
            GtkLayerShell.set_layer(self, GtkLayerShell.Layer.OVERLAY)
            GtkLayerShell.set_exclusive_zone(self, -1)
            edges = {"top": not bottom, "bottom": bottom, "left": "left" in corner, "right": right}
            for name, on in edges.items():
                edge = getattr(GtkLayerShell.Edge, name.upper())
                GtkLayerShell.set_anchor(self, edge, on)
                if on:
                    GtkLayerShell.set_margin(self, edge, args.margin)
            if hasattr(GtkLayerShell, "set_keyboard_mode"):
                GtkLayerShell.set_keyboard_mode(self, GtkLayerShell.KeyboardMode.NONE)
            else:
                GtkLayerShell.set_keyboard_interactivity(self, False)
        else:
            self.set_keep_above(True)
            self.set_type_hint(Gdk.WindowTypeHint.NOTIFICATION)
            self.stick()

        # Layout: [bubble][orb] for right corners, [orb][bubble] otherwise.
        outer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        outer.get_style_context().add_class("root")
        outer.set_valign(Gtk.Align.START if not bottom else Gtk.Align.END)
        self.add(outer)

        self.orb = Gtk.DrawingArea()
        pad = int(self.size * 0.45)
        self.orb.set_size_request(self.size + pad, self.size + pad)
        self.orb.set_valign(Gtk.Align.START if not bottom else Gtk.Align.END)
        self.orb.connect("draw", self.on_draw_orb)
        orb_box = Gtk.EventBox()
        orb_box.set_visible_window(False)
        orb_box.add(self.orb)
        orb_box.connect("button-press-event", self.on_orb_click)

        self.bubble = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        self.bubble.get_style_context().add_class("bubble")
        self.bubble.set_size_request(args.width, -1)
        self.bubble.set_valign(Gtk.Align.CENTER)
        self.state_lbl = self._label("state", "")
        self.said_lbl = self._label("said", "", wrap=True)
        self.step_lbl = self._label("step", "", wrap=True)
        self.reply_lbl = self._label("reply", "", wrap=True)
        self.prompt_lbl = self._label("prompt", "", wrap=True)
        self.btns = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        no = Gtk.Button(label="No")
        no.get_style_context().add_class("no")
        no.connect("clicked", lambda *_: self.answer(False))
        yes = Gtk.Button(label="Yes")
        yes.get_style_context().add_class("yes")
        yes.connect("clicked", lambda *_: self.answer(True))
        self.btns.pack_start(no, False, False, 0)
        self.btns.pack_start(yes, False, False, 0)
        for w in (self.state_lbl, self.said_lbl, self.step_lbl, self.reply_lbl, self.prompt_lbl, self.btns):
            self.bubble.pack_start(w, False, False, 0)
        self.bubble_rev = Gtk.Revealer()
        self.bubble_rev.set_transition_type(Gtk.RevealerTransitionType.SLIDE_LEFT if right else Gtk.RevealerTransitionType.SLIDE_RIGHT)
        self.bubble_rev.set_transition_duration(180)
        self.bubble_rev.add(self.bubble)

        if right:
            outer.pack_end(orb_box, False, False, 0)
            outer.pack_end(self.bubble_rev, False, False, 0)
        else:
            outer.pack_start(orb_box, False, False, 0)
            outer.pack_start(self.bubble_rev, False, False, 0)

        self.connect("draw", self.on_draw_bg)
        self.connect("size-allocate", lambda *_: self.update_input_region())
        self.connect("destroy", Gtk.main_quit)
        self.show_all()
        for w in (self.said_lbl, self.step_lbl, self.reply_lbl, self.prompt_lbl, self.btns):
            w.hide()
        self.set_state("offline")
        if not self.layer:
            GLib.idle_add(self.place_fallback)
        self.tick_id = GLib.timeout_add(33, self.tick)

    # -- helpers -------------------------------------------------------
    def _label(self, cls: str, text: str, wrap: bool = False) -> Gtk.Label:
        lbl = Gtk.Label(label=text, xalign=0)
        lbl.get_style_context().add_class(cls)
        if wrap:
            lbl.set_line_wrap(True)
            lbl.set_max_width_chars(42)
        return lbl

    def place_fallback(self) -> bool:
        display = Gdk.Display.get_default()
        mon = display.get_primary_monitor() or display.get_monitor(0)
        geo = mon.get_workarea() if mon else Gdk.Rectangle()
        w, h = self.get_size()
        m = self.args.margin
        x = geo.x + (geo.width - w - m if "right" in self.args.corner else m)
        y = geo.y + (geo.height - h - m if self.args.corner.startswith("bottom") else m)
        self.move(x, y)
        return False

    def update_input_region(self) -> None:
        gdkwin = self.get_window()
        if gdkwin is None:
            return
        interactive = self.confirm_id is not None or self.state not in ("idle", "offline")
        alloc = self.get_allocation()
        key = (interactive, alloc.width, alloc.height)
        if key == getattr(self, "_region_key", None):
            return
        self._region_key = key
        if interactive:
            region = cairo.Region(cairo.RectangleInt(0, 0, max(1, alloc.width), max(1, alloc.height)))
        else:
            region = cairo.Region()  # empty input region = click-through
        gdkwin.input_shape_combine_region(region, 0, 0)

    # -- state ---------------------------------------------------------
    def set_state(self, state: str) -> None:
        state = state if state in STATES else "idle"
        self.state = state
        colour = STATES[state][2]
        label = "OFFLINE" if state == "offline" else state.upper()
        self.state_lbl.set_markup(f'<span foreground="{colour}">● {label}</span>')
        if state in ("idle", "offline") and self.confirm_id is None:
            self.schedule_hide(4000 if self.bubble_rev.get_reveal_child() else 0)
        else:
            self.show_bubble()
        if state == "listening":
            self.reply_text = ""
            self.reply_lbl.hide()
            self.step_lbl.hide()
        self.update_input_region()
        self.orb.queue_draw()

    def show_bubble(self) -> None:
        if self.hide_timer:
            GLib.source_remove(self.hide_timer)
            self.hide_timer = 0
        self.bubble_rev.set_reveal_child(True)

    def schedule_hide(self, ms: int) -> None:
        if self.hide_timer:
            GLib.source_remove(self.hide_timer)
            self.hide_timer = 0

        def hide() -> bool:
            self.hide_timer = 0
            if self.confirm_id is None and self.state in ("idle", "offline"):
                self.bubble_rev.set_reveal_child(False)
                for w in (self.said_lbl, self.step_lbl, self.reply_lbl):
                    w.hide()
            return False

        if ms <= 0:
            hide()
        else:
            self.hide_timer = GLib.timeout_add(ms, hide)

    def on_status(self, ok: bool) -> bool:
        if ok != self.connected:
            self.connected = ok
            self.set_state("idle" if ok else "offline")
        return False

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
            text = _ellipsize(ev.get("text", ""), 160)
            ctx = self.said_lbl.get_style_context()
            (ctx.remove_class if ev.get("final") else ctx.add_class)("partial")
            self.said_lbl.set_text(f"“{text}”" if ev.get("final") else text)
            self.said_lbl.set_visible(bool(text))
            self.show_bubble()
        elif kind == "tool_call":
            args = ev.get("args") or {}
            shown = ", ".join(f"{k}={v}" for k, v in args.items()) if isinstance(args, dict) else ""
            self.step_lbl.set_text(_ellipsize(f"▸ {ev.get('name', '')}({shown})", 70))
            self.step_lbl.show()
            self.show_bubble()
        elif kind == "tool_result":
            mark = "✓" if ev.get("ok") else "✕"
            cur = self.step_lbl.get_text().lstrip("▸ ")
            self.step_lbl.set_text(f"{mark} {cur}")
        elif kind == "reply":
            text = str(ev.get("text", ""))
            if ev.get("progress"):
                self.reply_text = text
            elif ev.get("final"):
                self.reply_text = text or self.reply_text
            else:
                self.reply_text += text
            if self.reply_text.strip():
                self.reply_lbl.set_text(_ellipsize(self.reply_text, 220))
                self.reply_lbl.show()
                self.show_bubble()
        elif kind == "confirm":
            self.show_confirm(ev)
        elif kind == "confirm_result":
            self.hide_confirm()
        elif kind == "notify":
            self.reply_lbl.set_text(_ellipsize(f"{ev.get('title', '')}: {ev.get('body', '')}", 220))
            self.reply_lbl.show()
            self.show_bubble()
            if self.state == "idle":
                self.schedule_hide(6000)
        elif kind == "error":
            self.reply_lbl.set_text(_ellipsize(ev.get("message", "error"), 200))
            self.reply_lbl.show()
            self.show_bubble()
        return False

    def show_confirm(self, ev: dict) -> None:
        self.confirm_id = str(ev.get("id", "?"))
        risk = max(0, min(3, int(ev.get("risk", 2) or 0)))
        ctx = self.bubble.get_style_context()
        ctx.add_class("confirm")
        (ctx.add_class if risk >= 3 else ctx.remove_class)("high")
        self.state_lbl.set_markup(f'<span foreground="{RISK_COL[risk]}">● CONFIRM · {RISK[risk].upper()} RISK</span>')
        self.prompt_lbl.set_text(_ellipsize(ev.get("prompt", ""), 300))
        self.prompt_lbl.show()
        self.btns.show_all()
        self.show_bubble()
        self.update_input_region()

    def hide_confirm(self) -> None:
        self.confirm_id = None
        ctx = self.bubble.get_style_context()
        ctx.remove_class("confirm")
        ctx.remove_class("high")
        self.prompt_lbl.hide()
        self.btns.hide()
        self.set_state(self.state)

    def answer(self, approved: bool) -> None:
        post(self.args.url, self.args.token, "/api/confirm", {"approved": approved})
        self.hide_confirm()

    def on_orb_click(self, _w, _ev) -> bool:
        if self.state not in ("idle", "offline"):
            post(self.args.url, self.args.token, "/api/interrupt", {})
        return True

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


def _rounded(cr, x: float, y: float, w: float, h: float, r: float) -> None:
    r = min(r, w / 2, h / 2)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 1.5 * math.pi)
    cr.close_path()


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Incanta overlay orb")
    p.add_argument("--url", default="http://127.0.0.1:7777")
    p.add_argument("--token", default=None)
    p.add_argument("--corner", default="top-right", choices=["top-right", "top-left", "bottom-right", "bottom-left"])
    p.add_argument("--margin", type=int, default=18)
    p.add_argument("--size", type=int, default=56, help="orb diameter in px")
    p.add_argument("--width", type=int, default=300, help="bubble width in px")
    p.add_argument("--idle-opacity", type=float, default=0.55)
    p.add_argument("--no-layer-shell", action="store_true")
    p.add_argument("--demo", action="store_true", help="cycle through states without a server")
    return p.parse_args(argv)


def run_demo(win: Overlay) -> None:
    script = [
        (0.3, {"kind": "state", "state": "listening"}),
        (0.4, {"kind": "transcript", "text": "turn the volume down to thirty", "final": False}),
        (1.2, {"kind": "transcript", "text": "turn the volume down to thirty percent", "final": True}),
        (1.3, {"kind": "state", "state": "acting"}),
        (1.4, {"kind": "tool_call", "name": "set_volume", "args": {"percent": 30}, "risk": 1}),
        (1.8, {"kind": "tool_result", "name": "set_volume", "ok": True}),
        (1.9, {"kind": "state", "state": "speaking"}),
        (2.0, {"kind": "reply", "text": "Volume is 30%.", "final": True}),
        (3.4, {"kind": "confirm", "id": "c1", "prompt": "rm -rf ~/Downloads/old-isos", "risk": 3}),
    ]
    win.on_status(True)
    for delay, ev in script:
        GLib.timeout_add(int(delay * 1000), lambda e=ev: win.on_event(e) and False)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    win = Overlay(args)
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
