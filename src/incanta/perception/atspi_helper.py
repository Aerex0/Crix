#!/usr/bin/env python3
"""AT-SPI helper for Incanta. Runs under the *system* Python (needs gi + Atspi 2.0).

Stdlib + gi only: Incanta's venv usually has no PyGObject, so ``incanta.perception.atspi``
spawns this file with ``/usr/bin/python3`` and talks JSON to it.

Modes:
    atspi_helper.py serve                  JSON-lines server: one request per stdin line,
                                           one response per stdout line.
    atspi_helper.py apps                   one-shot: list applications on the a11y bus
    atspi_helper.py snapshot [--pid N] [--app NAME] [--depth D] [--all]

Requests (server mode)::

    {"id": 1, "cmd": "ping"}
    {"id": 2, "cmd": "apps"}
    {"id": 3, "cmd": "snapshot", "pid": 123, "app": "gedit", "max_depth": 40,
     "only_interactive": true, "max_elements": 1500, "title": "window title hint"}
    {"id": 4, "cmd": "act", "eid": "123/0.2.1", "action": "click", "text": null}

Responses: ``{"id": .., "ok": true, ...}`` or ``{"id": .., "ok": false, "error": ".."}``.

Element ids are ``"<pid>/<i>.<j>.<k>"``: child indices from the application root.
The server also keeps the live objects from the last snapshot so ``act`` does not
have to re-walk the tree.
"""

from __future__ import annotations

import json
import sys
import time
import warnings

warnings.filterwarnings("ignore", category=DeprecationWarning)

try:
    import gi

    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi  # type: ignore
except Exception as _e:  # pragma: no cover - depends on system
    Atspi = None
    _IMPORT_ERROR = f"{type(_e).__name__}: {_e}"
else:
    _IMPORT_ERROR = ""

INTERACTIVE_ROLES = {
    "push button", "toggle button", "check box", "radio button", "menu item",
    "check menu item", "radio menu item", "combo box", "entry", "password text",
    "spin button", "slider", "link", "page tab", "list item", "tree item",
    "table cell", "menu", "icon", "text", "scroll bar", "button", "switch",
    "tool button", "split button", "toggle", "editbar", "document web",
}
LABEL_ROLES = {"label", "static", "heading", "caption", "description term", "paragraph"}
TEXT_ROLES = {"entry", "text", "password text", "spin button", "slider", "combo box"}
CONTAINER_ROLES = {"menu bar", "tool bar", "page tab list", "list", "tree", "table", "tree table", "list box"}
KEEP_STATES = (
    "focused", "focusable", "selected", "checked", "pressed", "expanded", "collapsed",
    "expandable", "editable", "enabled", "sensitive", "active", "showing", "visible",
    "indeterminate", "multi_line", "selectable", "modal", "required", "read_only",
)

_handles: dict[str, object] = {}


def _state_names(obj) -> list[str]:
    try:
        ss = obj.get_state_set()
        out = []
        for st in ss.get_states():
            nick = st.value_nick.replace("-", "_")
            if nick in KEEP_STATES:
                out.append(nick)
        return out
    except Exception:
        return []


def _extents(obj, coord):
    try:
        e = obj.get_extents(coord)
        return [int(e.x), int(e.y), int(e.width), int(e.height)]
    except Exception:
        return None


def _actions(obj) -> list[str]:
    try:
        if obj.get_action_iface() is None:
            return []
        n = Atspi.Action.get_n_actions(obj)
        return [Atspi.Action.get_action_name(obj, i) or "" for i in range(min(n, 8))]
    except Exception:
        return []


def _text_value(obj, role: str) -> str | None:
    try:
        if obj.get_text_iface() is not None:
            n = Atspi.Text.get_character_count(obj)
            if n:
                return (Atspi.Text.get_text(obj, 0, min(n, 300)) or "")[:300]
    except Exception:
        pass
    try:
        if obj.get_value_iface() is not None:
            return str(round(Atspi.Value.get_current_value(obj), 3))
    except Exception:
        pass
    return None


def list_apps() -> list[dict]:
    desk = Atspi.get_desktop(0)
    out = []
    for i in range(desk.get_child_count()):
        try:
            app = desk.get_child_at_index(i)
            if app is None:
                continue
            frames = []
            for j in range(min(app.get_child_count(), 20)):
                w = app.get_child_at_index(j)
                if w is None:
                    continue
                frames.append({
                    "index": j,
                    "role": w.get_role_name(),
                    "name": w.get_name() or "",
                    "active": "active" in _state_names(w),
                    "screen": _extents(w, Atspi.CoordType.SCREEN),
                })
            out.append({
                "index": i,
                "name": app.get_name() or "",
                "pid": app.get_process_id(),
                "toolkit": _safe(lambda: app.get_toolkit_name()) or "",
                "children": app.get_child_count(),
                "frames": frames,
            })
        except Exception as e:  # app went away / hung
            out.append({"index": i, "name": "?", "pid": -1, "error": str(e), "frames": []})
    return out


def _safe(fn):
    try:
        return fn()
    except Exception:
        return None


def _find_app(pid: int | None, name: str | None):
    desk = Atspi.get_desktop(0)
    apps = []
    for i in range(desk.get_child_count()):
        app = _safe(lambda: desk.get_child_at_index(i))
        if app is not None:
            apps.append(app)
    if pid:
        for app in apps:
            if _safe(app.get_process_id) == pid:
                return app
    if name:
        q = name.lower()
        for app in apps:
            if (_safe(app.get_name) or "").lower() == q:
                return app
        for app in apps:
            n = (_safe(app.get_name) or "").lower()
            if n and (q in n or n in q):
                return app
    return None


def _pick_frames(app, title: str | None, all_frames: bool):
    frames = []
    for j in range(app.get_child_count()):
        w = _safe(lambda: app.get_child_at_index(j))
        if w is not None:
            frames.append((j, w))
    if all_frames or len(frames) <= 1:
        return frames
    active = [(j, w) for j, w in frames if "active" in _state_names(w)]
    if active:
        return active[:1]
    if title:
        t = title.lower()
        for j, w in frames:
            n = (_safe(w.get_name) or "").lower()
            if n and (n in t or t in n):
                return [(j, w)]
    showing = [(j, w) for j, w in frames if "showing" in _state_names(w)]
    return showing or frames


def snapshot(pid=None, app=None, max_depth=40, only_interactive=True, max_elements=1500,
             title=None, all_frames=False) -> dict:
    t0 = time.monotonic()
    a = _find_app(pid, app)
    if a is None:
        return {"ok": False, "error": "application not on the accessibility bus", "elements": []}
    apid = _safe(a.get_process_id) or 0
    aname = _safe(a.get_name) or ""
    elements: list[dict] = []
    frames_out = []
    visited = 0
    truncated = False

    def _outside(b, clip) -> bool:
        if not b or not clip or b[2] <= 0 or b[3] <= 0 or clip[2] <= 0 or clip[3] <= 0:
            return False
        return b[0] >= clip[0] + clip[2] or b[1] >= clip[1] + clip[3] or b[0] + b[2] <= clip[0] or b[1] + b[3] <= clip[1]

    def walk(obj, path, depth, frame_idx, clip, sib_labels):
        nonlocal visited, truncated
        if len(elements) >= max_elements:
            truncated = True
            return
        visited += 1
        states = _state_names(obj)
        # Prune hidden subtrees (big speed win on browsers / editors).
        if depth > 1 and "showing" not in states and "visible" not in states:
            return
        role = _safe(obj.get_role_name) or ""
        name = _safe(obj.get_name) or ""
        nchild = _safe(obj.get_child_count) or 0
        if name and role in LABEL_ROLES:
            sib_labels.append(name)
        actions = _actions(obj)
        interactive = bool(actions) or "focusable" in states or "editable" in states or role in INTERACTIVE_ROLES
        keep = depth > 0 and (interactive if only_interactive else (name or interactive or role in CONTAINER_ROLES))
        bbox = None
        if keep or (nchild and depth > 1):
            bbox = _extents(obj, Atspi.CoordType.SCREEN)
            # Scrolled-out rows still claim "showing" in GTK; drop what lies outside the window.
            if depth > 1 and _outside(bbox, clip):
                return
        if keep and bbox and bbox[2] > 0 and bbox[3] > 0:
            eid = f"{apid}/" + ".".join(map(str, path))
            elements.append({
                "id": eid,
                "role": role,
                "name": name[:200],
                "description": (_safe(obj.get_description) or "")[:200],
                "states": states,
                "bbox": bbox,
                "actions": actions,
                "text": _text_value(obj, role) if ("editable" in states or role in TEXT_ROLES) else None,
                "app": aname,
                "pid": apid,
                "children": nchild,
                "frame": frame_idx,
                "depth": depth,
                "_parent": tuple(path[:-1]),
            })
            _handles[eid] = obj
        if depth >= max_depth:
            return
        first = len(elements)
        labels: list[str] = []
        for k in range(min(nchild, 400)):
            ch = _safe(lambda: obj.get_child_at_index(k))
            if ch is not None:
                walk(ch, path + [k], depth + 1, frame_idx, clip, labels)
        if labels:
            ctx = " | ".join(labels)[:100]
            me = tuple(path)
            for el in elements[first:]:
                if el.get("_parent") == me and "context" not in el:
                    el["context"] = ctx

    _handles.clear()
    for j, w in _pick_frames(a, title, all_frames):
        frames_out.append({
            "index": j,
            "role": _safe(w.get_role_name) or "",
            "name": _safe(w.get_name) or "",
            "screen": _extents(w, Atspi.CoordType.SCREEN),
            "window": _extents(w, Atspi.CoordType.WINDOW),
        })
        walk(w, [j], 1, j, _extents(w, Atspi.CoordType.SCREEN), [])
    for el in elements:
        el.pop("_parent", None)
    return {
        "ok": True,
        "app": aname,
        "pid": apid,
        "toolkit": _safe(a.get_toolkit_name) or "",
        "frames": frames_out,
        "elements": elements,
        "visited": visited,
        "truncated": truncated,
        "ms": round((time.monotonic() - t0) * 1000, 1),
    }


def _resolve(eid: str):
    obj = _handles.get(eid)
    if obj is not None:
        return obj
    pid_s, _, path_s = eid.partition("/")
    app = _find_app(int(pid_s), None)
    if app is None:
        return None
    obj = app
    for part in path_s.split("."):
        if not part:
            continue
        obj = _safe(lambda: obj.get_child_at_index(int(part)))
        if obj is None:
            return None
    return obj


_ACTION_NAMES = {
    "click": ("click", "press", "activate", "jump", "open", "invoke", "select"),
    "toggle": ("toggle", "click", "press", "activate"),
    "select": ("select", "activate", "click", "press"),
    "expand": ("expand or contract", "expand", "open", "toggle", "activate", "click", "press"),
}


def _do_named_action(obj, wanted) -> str | None:
    if obj.get_action_iface() is None:
        return None
    names = [(Atspi.Action.get_action_name(obj, i) or "").lower() for i in range(Atspi.Action.get_n_actions(obj))]
    for w in wanted:
        for i, n in enumerate(names):
            if n == w or n.startswith(w):
                if Atspi.Action.do_action(obj, i):
                    return f"action:{n}"
    return None


def act(eid: str, action: str, text: str | None = None) -> dict:
    obj = _resolve(eid)
    if obj is None:
        return {"ok": False, "error": "element not found (UI changed?)"}
    try:
        if action == "focus":
            if obj.get_component_iface() is not None and Atspi.Component.grab_focus(obj):
                return {"ok": True, "method": "grab_focus"}
            return {"ok": False, "error": "element cannot take focus"}
        if action == "set_text":
            ET = Atspi.EditableText
            if obj.get_editable_text_iface() is None:
                return {"ok": False, "error": "element is not editable text"}
            if obj.get_component_iface() is not None:
                _safe(lambda: Atspi.Component.grab_focus(obj))
            if ET.set_text_contents(obj, text or ""):
                return {"ok": True, "method": "set_text_contents"}
            # Some toolkits only implement insert.
            n = Atspi.Text.get_character_count(obj) if obj.get_text_iface() is not None else 0
            if n:
                ET.delete_text(obj, 0, n)
            if ET.insert_text(obj, 0, text or "", len((text or "").encode())):
                return {"ok": True, "method": "insert_text"}
            return {"ok": False, "error": "toolkit refused to set text"}
        if action == "select":
            parent = _safe(obj.get_parent)
            has_sel = parent is not None and parent.get_selection_iface() is not None
            idx = _safe(obj.get_index_in_parent)
            if has_sel and idx is not None and idx >= 0 and Atspi.Selection.select_child(parent, idx):
                return {"ok": True, "method": "selection"}
        wanted = _ACTION_NAMES.get(action)
        if wanted is None:
            return {"ok": False, "error": f"unknown action {action}"}
        how = _do_named_action(obj, wanted)
        if how:
            return {"ok": True, "method": how}
        # Last AT-SPI resort: first action, whatever it is.
        if (obj.get_action_iface() is not None and Atspi.Action.get_n_actions(obj) > 0
                and action in ("click", "toggle") and Atspi.Action.do_action(obj, 0)):
            return {"ok": True, "method": "action:" + (Atspi.Action.get_action_name(obj, 0) or "0")}
        return {"ok": False, "error": "no suitable AT-SPI action"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def handle(req: dict) -> dict:
    cmd = req.get("cmd")
    if cmd == "ping":
        return {"ok": True, "pong": True, "python": sys.version.split()[0]}
    if Atspi is None:
        return {"ok": False, "error": f"Atspi unavailable: {_IMPORT_ERROR}"}
    if cmd == "apps":
        return {"ok": True, "apps": list_apps()}
    if cmd == "snapshot":
        return snapshot(
            pid=req.get("pid"),
            app=req.get("app"),
            max_depth=int(req.get("max_depth", 40)),
            only_interactive=bool(req.get("only_interactive", True)),
            max_elements=int(req.get("max_elements", 1500)),
            title=req.get("title"),
            all_frames=bool(req.get("all_frames", False)),
        )
    if cmd == "act":
        return act(str(req.get("eid", "")), str(req.get("action", "click")), req.get("text"))
    return {"ok": False, "error": f"unknown cmd {cmd!r}"}


def serve() -> None:
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception as e:
            out.write(json.dumps({"ok": False, "error": f"bad json: {e}"}) + "\n")
            out.flush()
            continue
        try:
            resp = handle(req)
        except Exception as e:  # never die
            resp = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        resp["id"] = req.get("id")
        out.write(json.dumps(resp) + "\n")
        out.flush()


def main(argv: list[str]) -> int:
    if Atspi is not None:
        try:
            Atspi.set_timeout(1500, 3000)  # ms; hung apps must not freeze Incanta
        except Exception:
            pass
    if not argv or argv[0] == "serve":
        serve()
        return 0
    cmd = argv[0]
    req: dict = {"cmd": cmd}
    it = iter(argv[1:])
    for a in it:
        if a == "--pid":
            req["pid"] = int(next(it))
        elif a == "--app":
            req["app"] = next(it)
        elif a == "--depth":
            req["max_depth"] = int(next(it))
        elif a == "--all":
            req["only_interactive"] = False
        elif a == "--eid":
            req["eid"] = next(it)
    print(json.dumps(handle(req), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
