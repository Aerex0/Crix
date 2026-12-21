#!/usr/bin/env python3
"""Screen stream helper: xdg-desktop-portal ScreenCast + PipeWire via GStreamer.

Runs under the *system* Python (it needs PyGObject with Gio and Gst, which
Incanta's virtualenv does not ship), the same way the accessibility helper
does. It talks to its parent over pipes:

  stdin   JSON lines: {"cmd": "grab"} | {"cmd": "stop"}
  stdout  a JSON header line per message, followed by ``len`` raw bytes when
          the header has a ``len`` field:
            {"type": "ready", "streams": [...], "restore_token": str|null, "cursor_mode": int}
            {"type": "thumb", "seq", "t", "w", "h", "len"}   grey thumbnail, at most ``--fps``
            {"type": "frame", "seq", "t", "width", "height", "stride", "format", "len"}  raw pixels
            {"type": "error", "code": "needs_grant"|"cancelled"|"portal"|"pipewire", "message"}
            {"type": "closed", "reason"}

Why this shape: the compositor only sends a frame when something on the
monitor was redrawn, so a static screen costs nothing. Each new frame is just
a buffer reference swap; at most ``--fps`` times a second the newest one is
reduced to a tiny grey thumbnail for the parent's change gate, and full pixels
cross the pipe only when the parent asks (a change worth keeping, or a model
frame). Timestamps are ``time.monotonic()``, which is CLOCK_MONOTONIC and so
comparable with the parent's clock.

The share dialog is shown only with ``--interactive``. Otherwise the helper
needs a restore token (env ``INCANTA_PORTAL_TOKEN``) from an earlier grant and
gives up with ``needs_grant`` if the portal does not answer quickly, closing
the session so no dialog is left on screen. Each successful start returns a
new single-use token, which the parent stores.

    python3 portal_helper.py probe                  read-only: portal + GStreamer facts
    python3 portal_helper.py serve [--interactive] [--fps 4] [--thumb-width 320]
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from typing import Any

DEST = "org.freedesktop.portal.Desktop"
OBJ = "/org/freedesktop/portal/desktop"
SC = "org.freedesktop.portal.ScreenCast"
SOURCE_MONITOR = 1
CURSOR_HIDDEN = 1
CURSOR_EMBEDDED = 2
PERSIST_UNTIL_REVOKED = 2
FORMATS = ("BGRx", "BGRA", "RGBx", "RGBA", "xRGB", "xBGR")


# ---------------------------------------------------------------------------
# Pure helpers (importable and testable without gi)
# ---------------------------------------------------------------------------


def request_path(unique_name: str, token: str) -> str:
    """Object path the portal answers a request on (sender ':1.42' -> '1_42')."""
    sender = unique_name.lstrip(":").replace(".", "_")
    return f"{OBJ}/request/{sender}/{token}"


def pick_cursor_mode(available: int) -> int:
    """Hidden cursor when offered: pointer motion is not a screen change."""
    if available & CURSOR_HIDDEN:
        return CURSOR_HIDDEN
    if available & CURSOR_EMBEDDED:
        return CURSOR_EMBEDDED
    return 0


def select_options(token: str, restore_token: str | None, cursor_mode: int, version: int) -> dict[str, tuple[str, Any]]:
    """SelectSources options as ``{key: (signature, value)}``."""
    opts: dict[str, tuple[str, Any]] = {
        "handle_token": ("s", token),
        "types": ("u", SOURCE_MONITOR),
        "multiple": ("b", False),
    }
    if cursor_mode:
        opts["cursor_mode"] = ("u", cursor_mode)
    if version >= 4:
        opts["persist_mode"] = ("u", PERSIST_UNTIL_REVOKED)
        if restore_token:
            opts["restore_token"] = ("s", restore_token)
    return opts


def parse_streams(streams: Any) -> list[dict[str, Any]]:
    """Normalise the ``streams`` result of Start: ``[(node, {props})]``."""
    out = []
    for item in streams or []:
        try:
            node, props = item
        except (TypeError, ValueError):
            continue
        props = dict(props or {})
        entry: dict[str, Any] = {"node": int(node)}
        for key in ("position", "size"):
            v = props.get(key)
            if v is not None and len(v) == 2:
                entry[key] = [int(v[0]), int(v[1])]
        if "source_type" in props:
            entry["source_type"] = int(props["source_type"])
        if "pipewire-serial" in props:
            entry["serial"] = int(props["pipewire-serial"])
        if "id" in props:
            entry["id"] = str(props["id"])
        out.append(entry)
    return out


def pipeline_description(fd: int, stream: dict[str, Any]) -> str:
    """GStreamer pipeline for one portal stream, shared-memory RGB only.

    The serial (ScreenCast v6) names the node exactly; the node id is the
    fallback for older portals. Plain ``video/x-raw`` caps keep DMA-BUF
    memory out, so every buffer can be mapped by the CPU.
    """
    target = f"target-object={stream['serial']}" if stream.get("serial") is not None else f"path={stream['node']}"
    caps = "video/x-raw,format={" + ",".join(FORMATS) + "}"
    return (f"pipewiresrc fd={fd} {target} do-timestamp=true always-copy=false client-name=incanta ! {caps} ! "
            "appsink name=sink emit-signals=true max-buffers=1 drop=true sync=false")


def thumb_bytes(data: bytes | memoryview, width: int, height: int, stride: int, fmt: str,
                thumb_width: int) -> tuple[bytes, int, int]:
    """Grey box-filtered thumbnail of a 32-bit frame: ``(bytes, w, h)``."""
    order = fmt.replace("x", "X").upper()
    try:
        import numpy as np

        arr = np.frombuffer(data, np.uint8, stride * height).reshape(height, stride)[:, : width * 4]
        arr = arr.reshape(height, width, 4)
        step = 2 if width >= thumb_width * 4 else 1
        sub = arr[::step, ::step]
        r, g, b = order.index("R"), order.index("G"), order.index("B")
        grey = (sub[..., r].astype(np.uint16) * 77 + sub[..., g].astype(np.uint16) * 150
                + sub[..., b].astype(np.uint16) * 29) >> 8
        block = max(1, sub.shape[1] // thumb_width)
        hh, ww = (grey.shape[0] // block) * block, (grey.shape[1] // block) * block
        if block > 1:
            grey = grey[:hh, :ww].reshape(hh // block, block, ww // block, block).mean(axis=(1, 3))
        grey = grey.astype(np.uint8)
        return grey.tobytes(), int(grey.shape[1]), int(grey.shape[0])
    except ImportError:
        from PIL import Image

        img = Image.frombuffer("RGB", (width, height), bytes(data), "raw", order, stride, 1).convert("L")
        tw = max(1, min(thumb_width, width))
        th = max(1, round(height * tw / width))
        img = img.resize((tw, th), Image.BOX)
        return img.tobytes(), tw, th


class Out:
    """Thread-safe framed writer on stdout."""

    def __init__(self, stream: Any = None) -> None:
        self.stream = stream or sys.stdout.buffer
        self.lock = threading.Lock()

    def send(self, header: dict[str, Any], payload: bytes | memoryview | None = None) -> None:
        if payload is not None:
            header = {**header, "len": len(payload)}
        line = (json.dumps(header) + "\n").encode()
        with self.lock:
            try:
                self.stream.write(line)
                if payload is not None:
                    self.stream.write(payload)
                self.stream.flush()
            except (BrokenPipeError, ValueError):
                os._exit(0)  # parent is gone


# ---------------------------------------------------------------------------
# Portal session (Gio)
# ---------------------------------------------------------------------------


def dialog_wait(interactive: bool, start_timeout: float) -> float:
    """Seconds to wait on a portal step that may be showing the share picker."""
    return 120.0 if interactive else start_timeout


class PortalError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class Portal:
    def __init__(self) -> None:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib

        self.Gio, self.GLib = Gio, GLib
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.unique = self.bus.get_unique_name()
        self.n = 0
        self.session: str | None = None

    def prop(self, name: str) -> Any:
        GLib = self.GLib
        res = self.bus.call_sync(DEST, OBJ, "org.freedesktop.DBus.Properties", "Get",
                                 GLib.Variant("(ss)", (SC, name)), GLib.VariantType("(v)"),
                                 self.Gio.DBusCallFlags.NONE, 5000, None)
        return res.unpack()[0]

    def _token(self) -> str:
        self.n += 1
        return f"incanta{os.getpid()}_{self.n}"

    def _vardict(self, opts: dict[str, tuple[str, Any]]) -> dict[str, Any]:
        return {k: self.GLib.Variant(sig, v) for k, (sig, v) in opts.items()}

    def request(self, method: str, build: Any, timeout: float) -> dict[str, Any]:
        """Call a portal method and wait for its Request.Response signal."""
        GLib = self.GLib
        token = self._token()
        path = request_path(self.unique, token)
        answer: dict[str, Any] = {}

        def on_response(_c: Any, _s: Any, _p: Any, _i: Any, _sig: Any, params: Any) -> None:
            code, results = params.unpack()
            answer["code"], answer["results"] = int(code), results

        sub = self.bus.signal_subscribe(DEST, "org.freedesktop.portal.Request", "Response", path, None,
                                        self.Gio.DBusSignalFlags.NONE,
                                        on_response)
        try:
            self.bus.call_sync(DEST, OBJ, SC, method, build(token), None, self.Gio.DBusCallFlags.NONE, 10000, None)
            ctx = GLib.MainContext.default()
            wake = GLib.timeout_add(100, lambda: True)
            deadline = time.monotonic() + timeout
            try:
                while "code" not in answer and time.monotonic() < deadline:
                    ctx.iteration(True)
            finally:
                GLib.source_remove(wake)
        finally:
            self.bus.signal_unsubscribe(sub)
        if "code" not in answer:
            raise PortalError("timeout", f"the portal did not answer {method} in {timeout:.0f} s")
        if answer["code"] == 1:
            raise PortalError("cancelled", "the share dialog was cancelled")
        if answer["code"] != 0:
            raise PortalError("portal", f"{method} failed (response {answer['code']})")
        return dict(answer["results"])

    def start(self, restore_token: str | None, interactive: bool, start_timeout: float) -> tuple[list[dict[str, Any]], str | None, int, int]:
        """Create, select and start a monitor session. Returns (streams, new_token, fd, cursor_mode)."""
        GLib = self.GLib
        version = int(self.prop("version"))
        cursor_mode = pick_cursor_mode(int(self.prop("AvailableCursorModes")))
        res = self.request("CreateSession", lambda tok: GLib.Variant("(a{sv})", (self._vardict(
            {"handle_token": ("s", tok), "session_handle_token": ("s", self._token())}),)), 10)
        self.session = str(res["session_handle"])
        session = self.session
        # Some portals (Hyprland's) show the share picker during SelectSources, others
        # during Start, so both steps get the time a person needs to choose.
        dialog_timeout = dialog_wait(interactive, start_timeout)
        try:
            self.request("SelectSources", lambda tok: GLib.Variant("(oa{sv})", (session, self._vardict(
                select_options(tok, restore_token, cursor_mode, version)))), dialog_timeout)
            res = self.request("Start", lambda tok: GLib.Variant("(osa{sv})", (session, "", self._vardict(
                {"handle_token": ("s", tok)}))), dialog_timeout)
        except PortalError as e:
            if e.code == "timeout" and not interactive:
                # A dialog is probably waiting for the user: take it down.
                self.close()
                raise PortalError("needs_grant", "screen sharing has not been granted yet; run `incanta capture --grant`") from e
            raise
        streams = parse_streams(res.get("streams"))
        if not streams:
            raise PortalError("portal", "the portal started no stream")
        out, fds = self.bus.call_with_unix_fd_list_sync(
            DEST, OBJ, SC, "OpenPipeWireRemote", GLib.Variant("(oa{sv})", (session, {})),
            GLib.VariantType("(h)"), self.Gio.DBusCallFlags.NONE, 10000, None, None)
        fd = fds.get(out.unpack()[0])
        return streams, res.get("restore_token"), fd, cursor_mode

    def close(self) -> None:
        if not self.session:
            return
        try:
            self.bus.call_sync(DEST, self.session, "org.freedesktop.portal.Session", "Close", None, None,
                               self.Gio.DBusCallFlags.NONE, 3000, None)
        except Exception:  # noqa: BLE001
            pass
        self.session = None


# ---------------------------------------------------------------------------
# Stream
# ---------------------------------------------------------------------------


class Stream:
    """Keeps the newest buffer; thumbnails on a timer; full pixels on request."""

    def __init__(self, out: Out, fd: int, stream: dict[str, Any], fps: float, thumb_width: int) -> None:
        import gi

        gi.require_version("Gst", "1.0")
        gi.require_version("GstVideo", "1.0")
        from gi.repository import Gst, GstVideo

        Gst.init(None)
        self.Gst, self.GstVideo = Gst, GstVideo
        self.out, self.fps, self.thumb_width = out, max(0.2, fps), thumb_width
        self.lock = threading.Lock()
        self.sample: Any = None
        self.info: Any = None
        self.t = 0.0
        self.seq = 0
        self.sent = 0
        self.alive = True
        self.pipeline = Gst.parse_launch(pipeline_description(fd, stream))
        sink = self.pipeline.get_by_name("sink")
        sink.connect("new-sample", self._on_sample)
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message::error", self._on_error)
        bus.connect("message::eos", lambda *_: self._end("the stream ended"))

    def _on_sample(self, sink: Any) -> int:
        sample = sink.emit("pull-sample")
        if sample is not None:
            with self.lock:
                if self.info is None or self.sample is None or sample.get_caps() != self.sample.get_caps():
                    self.info = self.GstVideo.VideoInfo.new_from_caps(sample.get_caps())
                self.sample, self.t = sample, time.monotonic()
                self.seq += 1
        return int(self.Gst.FlowReturn.OK)

    def _on_error(self, _bus: Any, msg: Any) -> None:
        err, _dbg = msg.parse_error()
        self.out.send({"type": "error", "code": "pipewire", "message": str(err.message)})
        self._end("pipeline error")

    def _end(self, reason: str) -> None:
        if self.alive:
            self.alive = False
            self.out.send({"type": "closed", "reason": reason})
            os._exit(0)

    def start(self) -> None:
        self.pipeline.set_state(self.Gst.State.PLAYING)
        threading.Thread(target=self._ticker, name="thumbs", daemon=True).start()

    def _current(self) -> tuple[Any, Any, float, int]:
        with self.lock:
            return self.sample, self.info, self.t, self.seq

    def _ticker(self) -> None:
        period = 1.0 / self.fps
        while self.alive:
            t0 = time.monotonic()
            sample, info, t, seq = self._current()
            if sample is not None and seq != self.sent:
                self.sent = seq
                buf = sample.get_buffer()
                ok, m = buf.map(self.Gst.MapFlags.READ)
                if ok:
                    try:
                        fmt = info.finfo.name
                        data, w, h = thumb_bytes(m.data, info.width, info.height, info.stride[0], fmt, self.thumb_width)
                    finally:
                        buf.unmap(m)
                    self.out.send({"type": "thumb", "seq": seq, "t": t, "w": w, "h": h}, data)
            time.sleep(max(0.0, period - (time.monotonic() - t0)))

    def grab(self) -> None:
        sample, info, t, seq = self._current()
        if sample is None:
            self.out.send({"type": "error", "code": "no_frame", "message": "no frame yet"})
            return
        buf = sample.get_buffer()
        ok, m = buf.map(self.Gst.MapFlags.READ)
        if not ok:
            self.out.send({"type": "error", "code": "no_frame", "message": "could not map the buffer"})
            return
        try:
            stride, h = info.stride[0], info.height
            self.out.send({"type": "frame", "seq": seq, "t": t, "width": info.width, "height": h,
                           "stride": stride, "format": info.finfo.name}, bytes(m.data[: stride * h]))
        finally:
            buf.unmap(m)

    def stop(self) -> None:
        self.alive = False
        self.pipeline.set_state(self.Gst.State.NULL)


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def probe() -> dict[str, Any]:
    """Read-only facts: no session is created, nothing is shown."""
    info: dict[str, Any] = {"python": sys.executable}
    try:
        import gi

        gi.require_version("Gst", "1.0")
        from gi.repository import Gst

        Gst.init(None)
        info["gstreamer"] = Gst.version_string()
        info["elements"] = {e: Gst.ElementFactory.find(e) is not None for e in ("pipewiresrc", "appsink")}
    except Exception as e:  # noqa: BLE001
        info["gstreamer_error"] = f"{type(e).__name__}: {e}"
    try:
        import numpy  # noqa: F401

        info["numpy"] = True
    except ImportError:
        info["numpy"] = False
    try:
        p = Portal()
        info["portal"] = {
            "version": int(p.prop("version")),
            "source_types": int(p.prop("AvailableSourceTypes")),
            "cursor_modes": int(p.prop("AvailableCursorModes")),
        }
    except Exception as e:  # noqa: BLE001
        info["portal_error"] = f"{type(e).__name__}: {e}"
    return info


def serve(argv: list[str]) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="portal_helper serve")
    ap.add_argument("--interactive", action="store_true")
    ap.add_argument("--fps", type=float, default=4.0)
    ap.add_argument("--thumb-width", type=int, default=320)
    ap.add_argument("--start-timeout", type=float, default=4.0)
    args = ap.parse_args(argv)
    out = Out()
    token = os.environ.pop("INCANTA_PORTAL_TOKEN", "") or None
    if not token and not args.interactive:
        out.send({"type": "error", "code": "needs_grant", "message": "no restore token; run `incanta capture --grant` once"})
        return 3
    try:
        portal = Portal()
        streams, new_token, fd, cursor_mode = portal.start(token, args.interactive, args.start_timeout)
        stream = Stream(out, fd, streams[0], args.fps, args.thumb_width)
    except PortalError as e:
        out.send({"type": "error", "code": e.code, "message": str(e)})
        return 3
    except Exception as e:  # noqa: BLE001
        out.send({"type": "error", "code": "portal", "message": f"{type(e).__name__}: {e}"})
        return 3

    from gi.repository import GLib

    loop = GLib.MainLoop()

    def on_closed(*_a: Any) -> None:
        out.send({"type": "closed", "reason": "the compositor ended the screen share"})
        os._exit(0)

    portal.bus.signal_subscribe(DEST, "org.freedesktop.portal.Session", "Closed", portal.session, None,
                                portal.Gio.DBusSignalFlags.NONE, on_closed)

    def commands() -> None:
        for line in sys.stdin:
            try:
                cmd = json.loads(line).get("cmd")
            except ValueError:
                continue
            if cmd == "grab":
                stream.grab()
            elif cmd == "stop":
                break
        stream.stop()
        portal.close()
        os._exit(0)

    stream.start()
    out.send({"type": "ready", "streams": streams, "restore_token": new_token, "cursor_mode": cursor_mode})
    threading.Thread(target=commands, name="commands", daemon=True).start()
    loop.run()
    return 0


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("probe", "serve"):
        print(__doc__, file=sys.stderr)
        return 2
    if argv[0] == "probe":
        print(json.dumps(probe()))
        return 0
    return serve(argv[1:])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
