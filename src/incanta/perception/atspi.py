"""Accessibility tree (AT-SPI) access for Incanta.

Incanta's venv normally has no PyGObject, so the real work happens in
``atspi_helper.py`` running under the system Python (which has ``gi``). This
module keeps one long-lived helper process (JSON lines over a pipe) and gives
the rest of Incanta a plain-Python API:

    els = snapshot()                       # interactive elements of the focused window
    hits = find("save button")             # fuzzy, best first
    act(hits[0], "click")                  # AT-SPI action, else coordinate click

Config:
  perception.atspi.enabled = true
  perception.atspi.python  = ""     # interpreter with gi + Atspi; "" = auto (/usr/bin/python3, python3)
  perception.atspi.helper  = ""     # override helper path
  perception.atspi.timeout = 8.0    # seconds per request
  perception.atspi.max_depth = 40
  perception.atspi.max_elements = 1500
"""

from __future__ import annotations

import json
import logging
import os
import select
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("incanta.perception.atspi")

HELPER_PATH = Path(__file__).with_name("atspi_helper.py")


def _cfg(key: str, default: Any) -> Any:
    try:
        from incanta.config import get_config

        return get_config().get(key, default)
    except Exception:  # noqa: BLE001
        return default


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------


@dataclass
class Element:
    id: str                                  # "<pid>/<i>.<j>.<k>" child-index path from the app root
    role: str
    name: str = ""
    description: str = ""
    states: list[str] = field(default_factory=list)
    bbox: tuple[int, int, int, int] = (0, 0, 0, 0)   # logical screen coords (corrected)
    actions: list[str] = field(default_factory=list)
    text: str | None = None
    app: str = ""
    pid: int = 0
    children: int = 0
    frame: int = 0
    depth: int = 0
    context: str = ""                        # sibling labels ("Row 5 | Size: 3 MB"), helps "delete next to Row 5"
    raw_bbox: tuple[int, int, int, int] = (0, 0, 0, 0)  # as reported by the toolkit

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Element":
        bbox = tuple(int(v) for v in (d.get("bbox") or (0, 0, 0, 0)))
        return cls(
            id=str(d.get("id", "")),
            role=d.get("role", "") or "",
            name=d.get("name", "") or "",
            description=d.get("description", "") or "",
            states=list(d.get("states") or []),
            bbox=bbox,  # type: ignore[arg-type]
            actions=list(d.get("actions") or []),
            text=d.get("text"),
            app=d.get("app", "") or "",
            pid=int(d.get("pid") or 0),
            children=int(d.get("children") or 0),
            frame=int(d.get("frame") or 0),
            depth=int(d.get("depth") or 0),
            context=d.get("context", "") or "",
            raw_bbox=bbox,  # type: ignore[arg-type]
        )

    @property
    def center(self) -> tuple[int, int]:
        x, y, w, h = self.bbox
        return (x + w // 2, y + h // 2)

    @property
    def label(self) -> str:
        """Best human label: name, else description, else text value."""
        return self.name or self.description or (self.text or "")[:60]

    @property
    def editable(self) -> bool:
        return "editable" in self.states

    def short(self, ref: str | None = None) -> str:
        """One compact line for the LLM: ``[ref] role "label" (state,...) @x,y``."""
        flags = [s for s in self.states if s in {"focused", "checked", "selected", "pressed", "expanded", "editable"}]
        if "enabled" not in self.states and "sensitive" not in self.states:
            flags.append("disabled")
        lab = self.label.replace("\n", " ")
        if len(lab) > 70:
            lab = lab[:67] + "..."
        parts = [f"[{ref or self.id}]", self.role, f'"{lab}"' if lab else ""]
        if self.text and self.text != self.label and self.role in {"entry", "text", "password text", "spin button", "combo box", "slider"}:
            v = self.text.replace("\n", " ")[:40]
            parts.append(f"value={v!r}" if self.role != "password text" else "value=***")
        if self.context and self.context != self.label:
            parts.append(f"near {self.context[:40]!r}")
        if flags:
            parts.append("(" + ",".join(flags) + ")")
        cx, cy = self.center
        parts.append(f"@{cx},{cy}")
        return " ".join(p for p in parts if p)


@dataclass
class Snapshot:
    ok: bool
    elements: list[Element]
    app: str = ""
    pid: int = 0
    toolkit: str = ""
    error: str = ""
    ms: float = 0.0
    offset: tuple[int, int] = (0, 0)
    window: Any = None
    truncated: bool = False


@dataclass
class ActResult:
    ok: bool
    method: str = ""
    detail: str = ""


class HelperError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Helper process
# ---------------------------------------------------------------------------


def find_python() -> str | None:
    """Find an interpreter that can import gi + Atspi."""
    cand = [_cfg("perception.atspi.python", "") or "", os.environ.get("INCANTA_ATSPI_PYTHON", ""), "/usr/bin/python3", "/usr/local/bin/python3", "/usr/bin/python"]
    which = shutil.which("python3")
    if which:
        cand.append(which)
    seen = set()
    for c in cand:
        if not c or c in seen or not os.path.exists(c):
            continue
        seen.add(c)
        try:
            r = subprocess.run([c, "-c", "import gi; gi.require_version('Atspi','2.0'); from gi.repository import Atspi"],
                               capture_output=True, timeout=5)
            if r.returncode == 0:
                return c
        except Exception:  # noqa: BLE001
            continue
    return None


class HelperClient:
    """Long-lived JSON-lines connection to atspi_helper.py."""

    def __init__(self, python: str | None = None, helper: str | Path | None = None, timeout: float | None = None) -> None:
        self._python = python
        self.helper = str(helper or _cfg("perception.atspi.helper", "") or HELPER_PATH)
        self.timeout = float(timeout or _cfg("perception.atspi.timeout", 8.0))
        self.proc: subprocess.Popen[bytes] | None = None
        self._lock = threading.Lock()
        self._seq = 0
        self._buf = b""

    @property
    def python(self) -> str:
        if not self._python:
            self._python = find_python()
            if not self._python:
                raise HelperError("no Python with gi/Atspi found; install python-gobject + at-spi2-core, or set perception.atspi.python")
        return self._python

    def _start(self) -> None:
        self.proc = subprocess.Popen(
            [self.python, "-W", "ignore", self.helper, "serve"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        self._buf = b""

    def close(self) -> None:
        p, self.proc = self.proc, None
        if p and p.poll() is None:
            try:
                p.kill()
                p.wait(timeout=2)
            except Exception:  # noqa: BLE001
                pass

    def _readline(self, deadline: float) -> bytes:
        assert self.proc and self.proc.stdout
        fd = self.proc.stdout.fileno()
        while b"\n" not in self._buf:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("accessibility helper timed out")
            r, _, _ = select.select([fd], [], [], left)
            if not r:
                continue
            chunk = os.read(fd, 1 << 16)
            if not chunk:
                raise HelperError("accessibility helper exited")
            self._buf += chunk
        line, _, self._buf = self._buf.partition(b"\n")
        return line

    def request(self, cmd: str, timeout: float | None = None, **args: Any) -> dict[str, Any]:
        with self._lock:
            for attempt in (1, 2):
                if self.proc is None or self.proc.poll() is not None:
                    self._start()
                self._seq += 1
                rid = self._seq
                try:
                    assert self.proc and self.proc.stdin
                    self.proc.stdin.write((json.dumps({"id": rid, "cmd": cmd, **args}) + "\n").encode())
                    deadline = time.monotonic() + (timeout or self.timeout)
                    while True:
                        resp = json.loads(self._readline(deadline))
                        if resp.get("id") == rid:
                            return resp
                except TimeoutError:
                    # A hung app can block the helper; kill it so the next call starts fresh.
                    self.close()
                    raise
                except (BrokenPipeError, HelperError, json.JSONDecodeError) as e:
                    self.close()
                    if attempt == 2:
                        raise HelperError(str(e)) from e
            raise HelperError("unreachable")


_CLIENT: HelperClient | None = None
_CLIENT_LOCK = threading.Lock()


def client() -> HelperClient:
    global _CLIENT
    with _CLIENT_LOCK:
        if _CLIENT is None:
            _CLIENT = HelperClient()
        return _CLIENT


def set_client(c: HelperClient | None) -> None:
    """Swap the helper client (tests inject a fake)."""
    global _CLIENT
    with _CLIENT_LOCK:
        _CLIENT = c


def enabled() -> bool:
    return bool(_cfg("perception.atspi.enabled", True))


# ---------------------------------------------------------------------------
# Window info (desktop adapter, with a Hyprland fallback)
# ---------------------------------------------------------------------------


@dataclass
class _Win:
    x: int
    y: int
    width: int
    height: int
    app_id: str = ""
    title: str = ""
    pid: int | None = None


def active_window() -> Any:
    try:
        from incanta.desktop import get_desktop

        w = get_desktop().active_window()
        if w is not None:
            return w
    except Exception:  # noqa: BLE001
        log.debug("desktop adapter unavailable", exc_info=True)
    if shutil.which("hyprctl") and os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        try:
            d = json.loads(subprocess.run(["hyprctl", "activewindow", "-j"], capture_output=True, text=True, timeout=2).stdout or "{}")
            if d.get("at"):
                return _Win(d["at"][0], d["at"][1], d["size"][0], d["size"][1], (d.get("class") or "").lower(), d.get("title", ""), d.get("pid"))
        except Exception:  # noqa: BLE001
            pass
    return None


def list_windows() -> list[Any]:
    try:
        from incanta.desktop import get_desktop

        return list(get_desktop().list_windows())
    except Exception:  # noqa: BLE001
        pass
    if shutil.which("hyprctl") and os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        try:
            out = json.loads(subprocess.run(["hyprctl", "clients", "-j"], capture_output=True, text=True, timeout=2).stdout or "[]")
            return [_Win(c["at"][0], c["at"][1], c["size"][0], c["size"][1], (c.get("class") or "").lower(), c.get("title", ""), c.get("pid")) for c in out]
        except Exception:  # noqa: BLE001
            pass
    return []


def compute_offset(frame_screen: list[int] | tuple[int, ...] | None, window: Any) -> tuple[int, int]:
    """Offset to add to toolkit-reported extents to get global logical coords.

    On Wayland most toolkits cannot know their global position, so SCREEN
    extents come back window-relative (frame at ~0,0) or all zero. If the frame
    origin already equals the compositor's window origin, no offset is needed.
    """
    if window is None or not frame_screen:
        return (0, 0)
    fx, fy, fw, fh = (list(frame_screen) + [0, 0, 0, 0])[:4]
    wx, wy = int(getattr(window, "x", 0)), int(getattr(window, "y", 0))
    if abs(fx - wx) <= 3 and abs(fy - wy) <= 3:
        return (0, 0)
    # Frame at (about) the origin, or anywhere else while the compositor says otherwise:
    # trust the compositor's window position.
    dx, dy = wx - fx, wy - fy
    if abs(dx) <= 2 and abs(dy) <= 2:
        return (0, 0)
    return (dx, dy)


def _clip(b: tuple[int, int, int, int], win: Any) -> tuple[int, int, int, int] | None:
    if win is None or not getattr(win, "width", 0):
        return b
    x, y, w, h = b
    x0, y0 = max(x, win.x), max(y, win.y)
    x1, y1 = min(x + w, win.x + win.width), min(y + h, win.y + win.height)
    if x1 - x0 < 2 or y1 - y0 < 2:
        return None
    return (x0, y0, x1 - x0, y1 - y0)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

_LAST: Snapshot | None = None


def last_snapshot() -> Snapshot | None:
    return _LAST


def list_apps() -> list[dict[str, Any]]:
    resp = client().request("apps")
    if not resp.get("ok"):
        raise HelperError(resp.get("error", "apps failed"))
    return resp.get("apps", [])


def _match_window_for_app(app: str) -> Any:
    from rapidfuzz import fuzz

    q = app.lower()
    best, score = None, 0
    for w in list_windows():
        s = max(fuzz.partial_ratio(q, (w.app_id or "").lower()), fuzz.partial_ratio(q, (w.title or "").lower()) - 10)
        if s > score:
            best, score = w, s
    return best if score >= 70 else None


def snapshot_full(
    app: str | None = None,
    max_depth: int | None = None,
    only_interactive: bool = True,
    window: Any = None,
    max_elements: int | None = None,
) -> Snapshot:
    """Snapshot one application's window. Default: the focused window."""
    global _LAST
    if not enabled():
        return Snapshot(False, [], error="AT-SPI disabled (perception.atspi.enabled = false)")
    win = window
    if win is None:
        win = _match_window_for_app(app) if app else active_window()
    req: dict[str, Any] = {
        "max_depth": int(max_depth or _cfg("perception.atspi.max_depth", 40)),
        "only_interactive": only_interactive,
        "max_elements": int(max_elements or _cfg("perception.atspi.max_elements", 1500)),
    }
    if win is not None and getattr(win, "pid", None):
        req["pid"] = int(win.pid)
        req["title"] = getattr(win, "title", "") or None
    if app:
        req["app"] = app
    elif win is not None:
        req["app"] = getattr(win, "app_id", "") or None
    try:
        resp = client().request("snapshot", **req)
    except Exception as e:  # noqa: BLE001
        snap = Snapshot(False, [], error=str(e), window=win)
        _LAST = snap
        return snap
    if not resp.get("ok"):
        who = (getattr(win, "app_id", "") or app or "this app")
        err = resp.get("error", "snapshot failed")
        if "not on the accessibility bus" in err:
            err = f"{who} does not expose an accessibility tree ({doctor_hint(who)})"
        snap = Snapshot(False, [], error=err, window=win)
        _LAST = snap
        return snap
    rpid = int(resp.get("pid") or 0)
    if win is not None and getattr(win, "pid", None) and rpid and int(win.pid) != rpid:
        win = None  # matched the wrong window by name: don't offset/clip by it
    frames = {f["index"]: f for f in resp.get("frames", [])}
    elements: list[Element] = []
    offsets: dict[int, tuple[int, int]] = {}
    for d in resp.get("elements", []):
        el = Element.from_dict(d)
        if el.frame not in offsets:
            offsets[el.frame] = compute_offset((frames.get(el.frame) or {}).get("screen"), win)
        dx, dy = offsets[el.frame]
        x, y, w, h = el.bbox
        clipped = _clip((x + dx, y + dy, w, h), win)
        if clipped is None:
            continue
        el.bbox = clipped
        elements.append(el)
    snap = Snapshot(
        True,
        elements,
        app=resp.get("app", ""),
        pid=int(resp.get("pid") or 0),
        toolkit=resp.get("toolkit", ""),
        ms=float(resp.get("ms") or 0),
        offset=next(iter(offsets.values()), (0, 0)),
        window=win,
        truncated=bool(resp.get("truncated")),
    )
    _LAST = snap
    return snap


def snapshot(app: str | None = None, max_depth: int | None = None, only_interactive: bool = True) -> list[Element]:
    """Interactive elements of the focused window (or ``app``'s window). Empty list if unavailable."""
    return snapshot_full(app=app, max_depth=max_depth, only_interactive=only_interactive).elements


_ROLE_ALIASES = {
    "button": {"push button", "button", "toggle button", "tool button", "split button"},
    "field": {"entry", "text", "password text", "spin button", "combo box", "editbar"},
    "input": {"entry", "text", "password text", "spin button", "combo box", "editbar"},
    "textbox": {"entry", "text", "password text"},
    "checkbox": {"check box", "check menu item", "switch", "toggle button"},
    "check box": {"check box", "check menu item", "switch", "toggle button"},
    "link": {"link"},
    "tab": {"page tab"},
    "menu": {"menu", "menu item", "check menu item", "radio menu item"},
    "menu item": {"menu item", "check menu item", "radio menu item"},
    "item": {"list item", "tree item", "table cell", "menu item"},
    "radio": {"radio button", "radio menu item"},
    "slider": {"slider", "scroll bar"},
    "dropdown": {"combo box"},
}
_ROLE_WORDS = {"button", "field", "input", "textbox", "checkbox", "link", "tab", "menu", "item", "radio", "slider", "dropdown", "box", "entry"}


def _role_ok(role: str | None, el_role: str) -> bool:
    if not role:
        return True
    r = role.lower().strip()
    return el_role == r or el_role in _ROLE_ALIASES.get(r, set()) or r in el_role


def score_element(query: str, el: Element) -> float:
    """0-100 fuzzy score of how well ``el`` matches a spoken description."""
    from rapidfuzz import fuzz

    q = query.lower().strip()
    words = q.split()
    role_hint = next((w for w in words if w in _ROLE_WORDS), None)
    core = " ".join(w for w in words if w not in _ROLE_WORDS and w not in {"the", "a", "an", "on", "click", "press"}) or q
    best = 0.0
    for field_, weight in ((el.name, 1.0), (el.description, 0.85), (el.text or "", 0.7)):
        if not field_:
            continue
        f = field_.lower().strip()
        if f == core:
            s = 100.0
        else:
            s = max(fuzz.ratio(core, f), fuzz.token_set_ratio(core, f) * 0.95, fuzz.partial_ratio(core, f) * (0.9 if len(f) >= len(core) else 0.75))
            if core in f:
                s = max(s, 88 + 10 * len(core) / max(len(f), 1))
        best = max(best, s * weight)
    if el.context:
        # "delete next to row 5": the name matches, sibling labels pick the right row.
        ctxl = el.context.lower()
        name_words = set(el.name.lower().split())
        rest = " ".join(w for w in core.split() if w not in name_words and w not in {"next", "to", "near", "beside", "for", "in", "of", "at"})
        if rest:
            if rest in ctxl:
                bonus = 12.0
            else:
                bonus = (fuzz.partial_ratio(rest, ctxl) - 60) / 4
            best = best + max(-6.0, min(bonus, 12.0)) if best >= 50 else max(best, fuzz.token_set_ratio(core, ctxl) * 0.8)
    if role_hint and best > 0:
        mapped = _ROLE_ALIASES.get(role_hint, {role_hint})
        if el.role in mapped or role_hint in el.role:
            best += 6
    if "showing" not in el.states and "visible" not in el.states:
        best -= 10
    if el.states and "enabled" not in el.states and "sensitive" not in el.states:
        best -= 8
    return min(best, 120.0)


def find(query: str, role: str | None = None, elements: list[Element] | None = None, app: str | None = None,
         min_score: float = 62.0, limit: int = 10) -> list[Element]:
    """Fuzzy-find elements by name/description/value, best first."""
    els = elements if elements is not None else snapshot(app=app)
    scored = []
    for el in els:
        if not _role_ok(role, el.role):
            continue
        s = score_element(query, el)
        if s >= min_score:
            scored.append((s, -el.depth, el))
    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [el for _, _, el in scored[:limit]]


def find_scored(query: str, elements: list[Element], role: str | None = None) -> list[tuple[float, Element]]:
    out = [(score_element(query, el), el) for el in elements if _role_ok(role, el.role)]
    out.sort(key=lambda t: t[0], reverse=True)
    return out


def _input():
    from incanta.input import get_input

    return get_input()


def act(element: Element, action: str = "click", text: str | None = None, fallback: bool = True) -> ActResult:
    """Perform ``action`` on an element: click | focus | set_text | toggle | select | expand.

    Tries the AT-SPI interface first (works even if the window is covered),
    then falls back to real input at the bbox center via ``incanta.input``.
    """
    err = ""
    if enabled():
        try:
            resp = client().request("act", eid=element.id, action=action, text=text)
            if resp.get("ok"):
                return ActResult(True, resp.get("method", "atspi"))
            err = resp.get("error", "")
        except Exception as e:  # noqa: BLE001
            err = str(e)
    if not fallback:
        return ActResult(False, "", err)
    x, y = element.center
    if element.bbox[2] <= 0 or element.bbox[3] <= 0:
        return ActResult(False, "", err or "element has no on-screen position")
    try:
        inp = _input()
        if action in ("click", "toggle", "select", "expand", "focus"):
            inp.click(x, y, "left", 1)
            return ActResult(True, f"input-click@{x},{y}", err)
        if action == "set_text":
            inp.click(x, y, "left", 1)
            time.sleep(0.05)
            inp.key("ctrl+a")
            inp.type_text(text or "")
            return ActResult(True, f"input-type@{x},{y}", err)
    except Exception as e:  # noqa: BLE001
        return ActResult(False, "", f"{err}; input fallback failed: {e}".strip("; "))
    return ActResult(False, "", err or f"unknown action {action}")


def doctor_hint(app_id: str) -> str:
    a = (app_id or "").lower()
    if any(k in a for k in ("chrom", "brave", "edge", "vivaldi", "opera", "code", "electron", "discord", "slack", "obsidian", "spotify")):
        return "Chromium/Electron: start it with --force-renderer-accessibility"
    if any(k in a for k in ("qt", "kde", "dolphin", "okular", "telegram", "vlc", "obs", "krita")):
        return "Qt: set QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1"
    if "firefox" in a or "librewolf" in a or "zen" in a or "thunderbird" in a:
        return "Firefox: enable toolkit-accessibility (gsettings) and restart it"
    if a in {"foot", "kitty", "alacritty", "wezterm", "ghostty"}:
        return "terminals expose no tree; use OCR/vision instead"
    return "run `incanta doctor` for accessibility setup"


def doctor_checks() -> list[tuple[bool, str, str]]:
    """Accessibility/perception health: list of (ok, message, fix)."""
    checks: list[tuple[bool, str, str]] = []
    py = find_python()
    if py:
        checks.append((True, f"AT-SPI helper Python: {py}", ""))
    else:
        checks.append((False, "No Python with gi + Atspi 2.0 for the accessibility helper",
                       "Install python-gobject and at-spi2-core (pacman -S python-gobject at-spi2-core / apt install python3-gi gir1.2-atspi-2.0), or set perception.atspi.python"))
    running = bool(shutil.which("pgrep")) and subprocess.run(["pgrep", "-f", "at-spi-bus-launcher"], capture_output=True).returncode == 0
    checks.append((running, "Accessibility bus (at-spi-bus-launcher) " + ("running" if running else "not running"),
                   "" if running else "Install at-spi2-core; it is D-Bus activated on first use"))
    ga = None
    if shutil.which("gsettings"):
        r = subprocess.run(["gsettings", "get", "org.gnome.desktop.interface", "toolkit-accessibility"], capture_output=True, text=True)
        if r.returncode == 0:
            ga = r.stdout.strip() == "true"
    if ga is not None:
        checks.append((ga, f"gsettings toolkit-accessibility = {str(ga).lower()}",
                       "" if ga else "gsettings set org.gnome.desktop.interface toolkit-accessibility true  (then restart apps; GTK, Firefox and Chromium read it)"))
    qt = os.environ.get("QT_LINUX_ACCESSIBILITY_ALWAYS_ON") == "1"
    checks.append((qt, "Qt apps accessibility " + ("forced on" if qt else "not forced (QT_LINUX_ACCESSIBILITY_ALWAYS_ON unset)"),
                   "" if qt else "echo 'QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1' >> ~/.config/environment.d/incanta.conf  (Hyprland: env = QT_LINUX_ACCESSIBILITY_ALWAYS_ON,1) and re-login"))
    if py:
        try:
            apps = list_apps()
            a11y_pids = {a.get("pid") for a in apps}
            missing = []
            for w in list_windows():
                if w.pid and w.pid not in a11y_pids:
                    missing.append(w.app_id or str(w.pid))
            missing = sorted(set(missing))
            checks.append((True, f"{len(apps)} applications on the accessibility bus", ""))
            if missing:
                chromium = [m for m in missing if "Chromium" in doctor_hint(m)]
                fix = "Windows without a tree fall back to OCR/vision."
                if chromium:
                    fix = ("For Chromium/Electron apps (" + ", ".join(chromium) + "): launch with --force-renderer-accessibility, "
                           "or add it to ~/.config/<browser>-flags.conf / ~/.config/electron-flags.conf. " + fix)
                checks.append((False, "Windows not exposing accessibility: " + ", ".join(missing), fix))
        except Exception as e:  # noqa: BLE001
            checks.append((False, f"AT-SPI helper failed: {e}", "Check perception.atspi.python"))
    from incanta.perception import screen

    ok, why = screen.ocr_available()
    checks.append((ok, "OCR (tesseract) available" if ok else f"OCR unavailable: {why}", "" if ok else "Optional: install tesseract for text grounding without a vision model"))
    backs = screen.available_backends()
    checks.append((bool(backs), "Screenshot backends: " + (", ".join(backs) or "none"),
                   "" if backs else "Install grim (wlroots/Hyprland/Sway), gnome-screenshot (GNOME) or spectacle (KDE)"))
    return checks


def format_elements(elements: list[Element], limit: int = 120) -> str:
    lines = [el.short() for el in elements[:limit]]
    if len(elements) > limit:
        lines.append(f"... {len(elements) - limit} more (filter by role or app)")
    return "\n".join(lines)


def get_by_id(eid: str, elements: list[Element] | None = None) -> Element | None:
    els = elements if elements is not None else (_LAST.elements if _LAST else [])
    return next((e for e in els if e.id == eid), None)
