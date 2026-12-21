"""Streaming backend: the ScreenCast portal + PipeWire, through ``portal_helper.py``.

The helper runs under the system Python (PyGObject + GStreamer). This side
starts it, reads its framed messages on a thread, keeps the newest thumbnail
for the ring, and asks for full pixels only when the ring or a model frame
needs them.

The share permission is asked once. The portal hands back a restore token
(persist mode "until revoked"); it is single-use, so every start stores the
new one in ``<state_dir>/capture/portal-token`` (mode 0600). Without a token
the backend refuses to start in the background: the first grant must be a
deliberate ``incanta capture --grant``, never a surprise dialog mid-task.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import IO, Any

import numpy as np

from incanta.perception.capture.backends import Backend, BackendError, crop_grab
from incanta.perception.capture.frame import Grab, Thumb, raw_image
from incanta.perception.screen import Rect, ScreenMap

log = logging.getLogger("incanta.perception.capture")

HELPER_PATH = Path(__file__).with_name("portal_helper.py")


# ---------------------------------------------------------------------------
# Restore token
# ---------------------------------------------------------------------------


class TokenStore:
    def __init__(self, path: Path | None = None) -> None:
        self._path = path

    @property
    def path(self) -> Path:
        if self._path is None:
            from incanta.config import get_config

            self._path = get_config().state_dir / "capture" / "portal-token"
        return self._path

    def load(self) -> str | None:
        try:
            return self.path.read_text().strip() or None
        except OSError:
            return None

    def save(self, token: str | None) -> None:
        if not token:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(token)
        os.replace(tmp, self.path)

    def clear(self) -> None:
        try:
            self.path.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Finding a Python that can run the helper
# ---------------------------------------------------------------------------

_PY_CHECK = ("import gi; gi.require_version('Gst','1.0'); gi.require_version('GstVideo','1.0'); "
             "from gi.repository import Gst, GstVideo, Gio; Gst.init(None); "
             "import sys; sys.exit(0 if Gst.ElementFactory.find('pipewiresrc') else 3)")
_PYTHON_CACHE: dict[str, str | None] = {}


def find_python(configured: str = "") -> str | None:
    """An interpreter with Gio, Gst and the pipewiresrc element, or None."""
    key = configured or "auto"
    if key in _PYTHON_CACHE:
        return _PYTHON_CACHE[key]
    cand = [configured, os.environ.get("INCANTA_CAPTURE_PYTHON", ""), "/usr/bin/python3", "/usr/local/bin/python3"]
    which = shutil.which("python3")
    if which:
        cand.append(which)
    found = None
    seen: set[str] = set()
    for c in cand:
        if not c or c in seen or not os.path.exists(c):
            continue
        seen.add(c)
        try:
            if subprocess.run([c, "-c", _PY_CHECK], capture_output=True, timeout=10).returncode == 0:
                found = c
                break
        except Exception:  # noqa: BLE001
            continue
    _PYTHON_CACHE[key] = found
    return found


# ---------------------------------------------------------------------------
# Wire format
# ---------------------------------------------------------------------------


def read_message(stream: IO[bytes]) -> tuple[dict[str, Any], bytes | None] | None:
    """One ``(header, payload)`` from the helper, or None at EOF."""
    line = stream.readline()
    if not line:
        return None
    header = json.loads(line)
    n = int(header.get("len", -1))
    if n < 0:
        return header, None
    payload = stream.read(n)
    if len(payload) != n:
        return None
    return header, payload


# ---------------------------------------------------------------------------
# Backend
# ---------------------------------------------------------------------------


class PortalBackend(Backend):
    name = "portal"
    streaming = True
    default_fps = 4.0

    def __init__(self, thumb_width: int = 320, fps: float = 4.0, interactive: bool = False,
                 python: str = "", tokens: TokenStore | None = None, command: list[str] | None = None,
                 ready_timeout: float | None = None, grab_timeout: float = 2.0) -> None:
        super().__init__(thumb_width)
        self.fps = fps
        self.interactive = interactive
        self.python = python
        self.tokens = tokens or TokenStore()
        self.command = command
        self.ready_timeout = ready_timeout if ready_timeout is not None else (180.0 if interactive else 10.0)
        self.grab_timeout = grab_timeout
        self.proc: subprocess.Popen[bytes] | None = None
        self.stream: dict[str, Any] = {}
        self.error: tuple[str, str] | None = None
        self.closed = False
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._thumb: Thumb | None = None
        self._frame_cv = threading.Condition()
        self._frame: tuple[dict[str, Any], bytes] | None = None
        self._grab_lock = threading.Lock()

    # -- lifecycle -------------------------------------------------------------

    def _cmd(self) -> list[str]:
        if self.command is not None:
            return list(self.command)
        py = find_python(self.python)
        if not py:
            raise BackendError("no system Python with PyGObject + GStreamer pipewiresrc (install python-gobject, gst-plugin-pipewire)")
        cmd = [py, "-W", "ignore", str(HELPER_PATH), "serve", "--fps", str(self.fps), "--thumb-width", str(self.thumb_width)]
        if self.interactive:
            cmd.append("--interactive")
        return cmd

    def start(self) -> None:
        token = self.tokens.load()
        if not token and not self.interactive:
            raise BackendError("screen sharing not granted yet (run `incanta capture --grant` once)")
        env = dict(os.environ)
        env.pop("INCANTA_PORTAL_TOKEN", None)
        if token:
            env["INCANTA_PORTAL_TOKEN"] = token  # env, not argv: argv is world-readable in /proc
        self.proc = subprocess.Popen(self._cmd(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, env=env)
        threading.Thread(target=self._reader, name="incanta-portal-reader", daemon=True).start()
        if not self._ready.wait(self.ready_timeout):
            self.stop()
            raise BackendError("the screen stream did not start in time")
        if self.error is not None:
            code, msg = self.error
            if code in ("needs_grant", "cancelled"):
                self.tokens.clear()
            self.stop()
            raise BackendError(f"portal: {msg} ({code})")

    def stop(self) -> None:
        p, self.proc = self.proc, None
        if p is None:
            return
        try:
            if p.stdin and p.poll() is None:
                p.stdin.write(b'{"cmd": "stop"}\n')
                p.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass
        try:
            p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait(timeout=2)
        for f in (p.stdin, p.stdout):
            try:
                if f:
                    f.close()
            except OSError:
                pass

    def child_pids(self) -> list[int]:
        return [self.proc.pid] if self.proc and self.proc.poll() is None else []

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None and not self.closed

    # -- messages ---------------------------------------------------------------

    def _reader(self) -> None:
        proc = self.proc
        assert proc is not None and proc.stdout is not None
        out = proc.stdout
        while True:
            try:
                msg = read_message(out)
            except (ValueError, OSError):
                msg = None
            if msg is None:
                break
            self._handle(*msg)
        self.closed = True
        self._ready.set()
        with self._frame_cv:
            self._frame_cv.notify_all()

    def _handle(self, header: dict[str, Any], payload: bytes | None) -> None:
        kind = header.get("type")
        if kind == "thumb" and payload is not None:
            w, h = int(header["w"]), int(header["h"])
            grey = np.frombuffer(payload, np.uint8, w * h).reshape(h, w)
            with self._lock:
                self._thumb = Thumb(grey, float(header["t"]), int(header["seq"]))
        elif kind == "frame" and payload is not None:
            with self._frame_cv:
                self._frame = (header, payload)
                self._frame_cv.notify_all()
        elif kind == "ready":
            streams = header.get("streams") or []
            self.stream = streams[0] if streams else {}
            self.tokens.save(header.get("restore_token"))
            self.layout = self._stream_rect()
            self._ready.set()
        elif kind == "error":
            self.error = (str(header.get("code", "")), str(header.get("message", "")))
            # Right after start the stream has no frame yet; callers retry, so it is not a warning.
            level = logging.DEBUG if self.error[0] == "no_frame" else logging.WARNING
            log.log(level, "screen stream: %s", self.error[1])
            self._ready.set()
            with self._frame_cv:
                self._frame_cv.notify_all()
        elif kind == "closed":
            self.closed = True

    def _stream_rect(self, frame_size: tuple[int, int] | None = None) -> Rect | None:
        pos = self.stream.get("position") or [0, 0]
        size = self.stream.get("size")
        if size and size[0] > 0 and size[1] > 0:
            return Rect(int(pos[0]), int(pos[1]), int(size[0]), int(size[1]))
        if frame_size:
            return Rect(int(pos[0]), int(pos[1]), frame_size[0], frame_size[1])
        return None

    # -- Backend API ---------------------------------------------------------------

    def thumb(self) -> Thumb | None:
        with self._lock:
            th, self._thumb = self._thumb, None
        return th

    def grab(self, region: Rect | None = None, fresh: bool = False) -> Grab:
        if not self.alive or self.proc is None or self.proc.stdin is None:
            raise BackendError("the screen stream is not running")
        with self._grab_lock:
            with self._frame_cv:
                self._frame = None
                self.error = None
            try:
                self.proc.stdin.write(b'{"cmd": "grab"}\n')
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as e:
                raise BackendError(f"the screen stream went away: {e}") from e
            deadline = time.monotonic() + self.grab_timeout
            with self._frame_cv:
                while self._frame is None and self.error is None and not self.closed:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise BackendError("the screen stream did not answer a grab")
                    self._frame_cv.wait(left)
                if self._frame is None:
                    raise BackendError(self.error[1] if self.error else "the screen stream closed")
                header, payload = self._frame
        img = raw_image(payload, int(header["width"]), int(header["height"]), int(header["stride"]), str(header["format"]))
        rect = self._stream_rect((img.width, img.height))
        if self.layout is None:
            self.layout = rect
        if rect is not None:
            smap = ScreenMap(rect.x, rect.y, img.width / rect.width, img.height / rect.height)
        else:
            smap = ScreenMap()
        grab = Grab(img, smap, float(header["t"]), int(header["seq"]), self.name)
        return crop_grab(grab, region) if region is not None else grab


def probe(python: str = "") -> dict[str, Any]:
    """Run the helper's read-only probe (portal version, GStreamer elements)."""
    py = find_python(python) or "/usr/bin/python3"
    if not os.path.exists(py):
        return {"error": "no system python3"}
    try:
        proc = subprocess.run([py, "-W", "ignore", str(HELPER_PATH), "probe"], capture_output=True, text=True, timeout=15)
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}
