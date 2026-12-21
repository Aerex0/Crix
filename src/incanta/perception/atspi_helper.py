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
    {"id": 5, "cmd": "elements", "pid": 123, "title": "..", "max_elements": 400, "watch": true}
    {"id": 6, "cmd": "el_act", "key": "123:/org/a11y/atspi/accessible/42", "action": "press",
     "role": "push button", "name": "Send", "rect": [10, 20, 80, 30], "text": null}
    {"id": 7, "cmd": "wait_change", "since": 12345.6, "pid": 123, "timeout_ms": 1500}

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
    from gi.repository import Atspi, GLib  # type: ignore
except Exception as _e:  # pragma: no cover - depends on system
    Atspi = None
    GLib = None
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


def _text_is(obj, want: str) -> bool:
    """True when the field now holds exactly ``want``; fields that cannot be read back are trusted."""
    try:
        if obj.get_text_iface() is None:
            return True
        n = Atspi.Text.get_character_count(obj)
        return (Atspi.Text.get_text(obj, 0, n) or "") == want
    except Exception:
        return True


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
    return act_obj(obj, action, text)


def act_obj(obj, action: str, text: str | None = None) -> dict:
    """Run one action on a live accessible: focus | set_text | select | click | toggle | expand."""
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
            want = text or ""
            if ET.set_text_contents(obj, want) and _text_is(obj, want):
                return {"ok": True, "method": "set_text_contents"}
            # Some toolkits only implement insert, and GTK location bars can keep
            # the old text next to the new: clear everything, insert, read back.
            n = Atspi.Text.get_character_count(obj) if obj.get_text_iface() is not None else 0
            if n:
                ET.delete_text(obj, 0, n)
            if ET.insert_text(obj, 0, want, len(want.encode())) and _text_is(obj, want):
                return {"ok": True, "method": "insert_text"}
            return {"ok": False, "error": "toolkit did not keep the text exactly as given"}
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


# ---------------------------------------------------------------------------
# Element table (fast path for incanta.perception.elements)
# ---------------------------------------------------------------------------
#
# ``elements`` answers "what can I act on in the focused window" in one round
# trip. Where the toolkit implements the Collection interface (GTK3 and other
# ATK apps, Firefox) a single GetMatches call returns every showing actionable
# node, so only those nodes cost a property read; elsewhere a pruned walk does
# the same job. Each element carries a stable key (pid + D-Bus object path):
# toolkits keep that path for the object's lifetime, so the same button keeps
# the same key between snapshots, and ``el_act`` can find it again cheaply.

EL_ROLES = (
    "push button", "toggle button", "check box", "radio button", "menu item",
    "check menu item", "radio menu item", "combo box", "entry", "text", "spin button",
    "slider", "link", "page tab", "list item", "tree item", "table cell", "switch",
    "button", "tool button", "split button", "menu", "search box", "editbar",
)
EL_STATES = (
    "focused", "checked", "selected", "pressed", "expanded", "editable", "enabled",
    "sensitive", "multi_line", "read_only", "indeterminate", "modal",
)
LAYER_ROLES = {"window", "menu", "popup menu", "dialog", "alert", "file chooser"}
_INT_MIN = -(2 ** 31)

_el_handles: dict[str, object] = {}


def _el_states(obj) -> list[str]:
    try:
        return [n for n in (st.value_nick.replace("-", "_") for st in obj.get_state_set().get_states())
                if n in EL_STATES or n in ("showing", "visible", "defunct")]
    except Exception:
        return ["defunct"]


def _key(obj, pid: int) -> str | None:
    path = getattr(obj, "path", None)
    return f"{pid}:{path}" if path else None


def _visible_in(b, clip) -> bool:
    """True when the rect is real and at least partly inside the clip rect."""
    if not b or b[2] <= 0 or b[3] <= 0 or b[0] <= _INT_MIN or b[1] <= _INT_MIN:
        return False
    if not clip or clip[2] <= 0 or clip[3] <= 0:
        return True
    return not (b[0] >= clip[0] + clip[2] or b[1] >= clip[1] + clip[3]
                or b[0] + b[2] <= clip[0] or b[1] + b[3] <= clip[1])


def _el_record(obj, pid: int, role: str, clip, layer: str) -> dict | None:
    """Read one candidate node; None when it is hidden, off-screen or secret."""
    if role == "password text":
        return None
    states = _el_states(obj)
    if "showing" not in states or "defunct" in states:
        return None
    if role == "text" and "editable" not in states:
        return None  # static text runs: not actionable, and very numerous
    b = _extents(obj, Atspi.CoordType.SCREEN)
    if not _visible_in(b, clip):
        return None
    key = _key(obj, pid)
    if key is None:
        return None
    name = (_safe(obj.get_name) or "").strip()
    if not name:
        name = (_safe(obj.get_description) or "").strip()
    value = None
    if "editable" in states or role in ("combo box", "spin button", "slider", "entry"):
        value = _text_value(obj, role)
    _el_handles[key] = obj
    rec = {"k": key, "r": role, "n": name[:160], "s": [s for s in states if s in EL_STATES], "b": b}
    if value is not None:
        rec["v"] = value[:160]
    if layer:
        rec["l"] = layer
    return rec


def _role_enum(names):
    out = []
    for n in names:
        attr = n.upper().replace(" ", "_")
        r = getattr(Atspi.Role, attr, None)
        if r is not None:
            out.append(r)
    return out


def _collect_matches(frame, limit: int):
    """All showing nodes with an actionable role, via one Collection call. None if unsupported."""
    try:
        if frame.get_collection_iface() is None:
            return None
        ss = Atspi.StateSet.new([Atspi.StateType.SHOWING])
        rule = Atspi.MatchRule.new(ss, Atspi.CollectionMatchType.ALL, None, Atspi.CollectionMatchType.NONE,
                                   _role_enum(EL_ROLES), Atspi.CollectionMatchType.ANY, None,
                                   Atspi.CollectionMatchType.NONE, False)
        return list(Atspi.Collection.get_matches(frame, rule, Atspi.CollectionSortOrder.CANONICAL, limit, True))
    except Exception:
        return None


def _walk_matches(frame, limit: int, max_depth: int, budget_s: float):
    """Pruned depth-first walk for toolkits without Collection (GTK4, Qt, Chromium)."""
    wanted = set(EL_ROLES)
    out: list = []
    deadline = time.monotonic() + budget_s
    truncated = False

    def walk(obj, depth):
        nonlocal truncated
        if len(out) >= limit or time.monotonic() > deadline:
            truncated = True
            return
        role = _safe(obj.get_role_name) or ""
        if role == "password text":
            return  # never descend into secrets
        if depth > 0:
            st = _el_states(obj)
            if "showing" not in st:
                return
        if role in wanted and depth > 0:
            out.append(obj)
        if depth >= max_depth:
            return
        n = _safe(obj.get_child_count) or 0
        for i in range(min(n, 300)):
            ch = _safe(lambda: obj.get_child_at_index(i))
            if ch is not None:
                walk(ch, depth + 1)

    walk(frame, 0)
    return out, truncated


def _layer_frames(app, main_idx: int):
    """Other showing top-levels of the app that sit on top: open menus, popovers, dialogs."""
    out = []
    for j in range(min(_safe(app.get_child_count) or 0, 20)):
        if j == main_idx:
            continue
        w = _safe(lambda: app.get_child_at_index(j))
        if w is None:
            continue
        role = _safe(w.get_role_name) or ""
        if role in LAYER_ROLES and "showing" in _el_states(w):
            out.append((j, w, role))
    return out[:4]


def elements(pid=None, app=None, title=None, max_elements=1000, max_depth=60, budget_ms=400, method="auto") -> dict:
    """Actionable, visible elements of the app's focused window, open menus/dialogs first."""
    t0 = time.monotonic()
    a = _find_app(pid, app)
    if a is None:
        return {"ok": False, "error": "application not on the accessibility bus"}
    apid = _safe(a.get_process_id) or 0
    frames = _pick_frames(a, title, False)
    if not frames:
        return {"ok": False, "error": "application has no windows"}
    main_idx, main = frames[0]
    if len(_el_handles) > 5000:
        _el_handles.clear()
    out: list[dict] = []
    used = "collection"
    truncated = False
    seen: set[str] = set()
    targets = [(j, w, role) for j, w, role in _layer_frames(a, main_idx)] + [(main_idx, main, "")]
    for j, frame, layer in targets:
        clip = _extents(frame, Atspi.CoordType.SCREEN)
        nodes = _collect_matches(frame, max_elements) if method != "walk" else None
        # Some toolkits advertise Collection but answer with nothing: walk instead.
        if nodes is None or (not nodes and (_safe(frame.get_child_count) or 0) > 0):
            used = "walk"
            left = max(0.05, budget_ms / 1000 - (time.monotonic() - t0))
            nodes, cut = _walk_matches(frame, max_elements, max_depth, left)
            truncated = truncated or cut
        elif len(nodes) >= max_elements:
            truncated = True
        for obj in nodes:
            role = _safe(obj.get_role_name) or ""
            rec = _el_record(obj, apid, role, clip, layer)
            if rec is not None and rec["k"] not in seen:
                seen.add(rec["k"])
                out.append(rec)
    return {
        "ok": True,
        "app": _safe(a.get_name) or "",
        "pid": apid,
        "toolkit": _safe(a.get_toolkit_name) or "",
        "frame": {"index": main_idx, "key": _key(main, apid) or "", "name": _safe(main.get_name) or "",
                  "screen": _extents(main, Atspi.CoordType.SCREEN)},
        "elements": out,
        "method": used,
        "truncated": truncated,
        "ms": round((time.monotonic() - t0) * 1000, 1),
    }


def _same_rect(a, b, tol: int = 4) -> bool:
    return bool(a) and bool(b) and all(abs(int(x) - int(y)) <= tol for x, y in zip(a, b))


def el_act(key: str, action: str, role: str = "", name: str = "", rect=None, text=None) -> dict:
    """Act on a keyed element after re-reading it; refuse when it is not what the table showed."""
    obj = _el_handles.get(key)
    if obj is None:
        return {"ok": False, "error": "stale_target", "detail": "element is gone (window changed)"}
    states = _el_states(obj)
    cur_role = _safe(obj.get_role_name) or ""
    if "defunct" in states or "showing" not in states:
        return {"ok": False, "error": "stale_target", "detail": "element is no longer shown"}
    if cur_role == "password text":
        return {"ok": False, "error": "refused", "detail": "password fields are off limits"}
    cur_name = (_safe(obj.get_name) or "").strip() or (_safe(obj.get_description) or "").strip()
    cur_rect = _extents(obj, Atspi.CoordType.SCREEN)
    if cur_role != role:
        return {"ok": False, "error": "stale_target", "detail": f"role is now {cur_role!r}"}
    if cur_name[:160] != (name or ""):
        return {"ok": False, "error": "stale_target", "detail": f"name is now {cur_name[:60]!r}"}
    if rect is not None and not _same_rect(cur_rect, rect):
        return {"ok": False, "error": "stale_target", "detail": f"moved to {cur_rect}"}
    if "enabled" not in states and "sensitive" not in states and action != "focus":
        return {"ok": False, "error": "disabled", "detail": "element is disabled"}
    if action == "check":
        return {"ok": True, "method": "check"}
    try:
        if action == "press":
            r = act_obj(obj, "click")
        elif action == "focus":
            r = act_obj(obj, "focus")
        elif action in ("set", "type"):
            r = _type_obj(obj, text or "", replace=(action == "set"))
        else:
            return {"ok": False, "error": "bad_action", "detail": action}
    except Exception as e:
        return {"ok": False, "error": "failed", "detail": f"{type(e).__name__}: {e}"}
    if not r.get("ok"):
        return {"ok": False, "error": "failed", "detail": r.get("error", "")}
    return {"ok": True, "method": r.get("method", "")}


def _type_obj(obj, text: str, replace: bool) -> dict:
    """Insert at the caret (type) or replace the contents (set) through EditableText."""
    ET = Atspi.EditableText
    if obj.get_editable_text_iface() is None:
        return {"ok": False, "error": "element is not editable text"}
    if obj.get_component_iface() is not None:
        _safe(lambda: Atspi.Component.grab_focus(obj))
    if replace:
        return act_obj(obj, "set_text", text)
    pos = 0
    if obj.get_text_iface() is not None:
        pos = _safe(lambda: Atspi.Text.get_caret_offset(obj))
        if pos is None or pos < 0:
            pos = _safe(lambda: Atspi.Text.get_character_count(obj)) or 0
    if ET.insert_text(obj, pos, text, len(text.encode())):
        return {"ok": True, "method": "insert_text"}
    return {"ok": False, "error": "toolkit refused to insert text"}


# ---------------------------------------------------------------------------
# Change events (settle signal)
# ---------------------------------------------------------------------------
#
# ``watch`` subscribes once to the events that mean "the UI reacted" and keeps
# a short timestamped log; ``wait_change`` answers from the log or parks until
# the next matching event. Timestamps use CLOCK_MONOTONIC, which Python's
# time.monotonic() shares across processes, so the caller's ``since`` compares
# directly. This only works in the GLib-loop server below.

WATCH_KINDS = (
    "object:state-changed:focused", "object:state-changed:checked", "object:state-changed:selected",
    "object:state-changed:expanded", "object:state-changed:showing", "object:state-changed:sensitive",
    "object:property-change:accessible-name", "object:children-changed", "object:text-changed",
    "object:property-change:accessible-value", "window:activate", "window:create", "window:destroy",
)


class _Watch:
    def __init__(self) -> None:
        from collections import deque

        self.log = deque(maxlen=512)
        self.listener = None
        self.waiter = None  # (rid, since, pid, timeout_source)
        self.reply = None   # callable(dict) set by the server

    def start(self) -> bool:
        if self.listener is not None:
            return True
        try:
            self.listener = Atspi.EventListener.new(self._on_event)
            for kind in WATCH_KINDS:
                self.listener.register(kind)
            return True
        except Exception:
            self.listener = None
            return False

    def _on_event(self, ev, *_a) -> None:
        t = time.monotonic()
        try:
            src = ev.source
            pid = _safe(src.get_process_id) if src is not None else None
        except Exception:
            pid = None
        kind = getattr(ev, "type", "") or ""
        self.log.append((t, pid, kind))
        w = self.waiter
        if w is not None and t > w[1] and (not w[2] or w[2] == pid):
            self._finish(True, t, kind)

    def find(self, since: float, pid):
        for t, p, kind in self.log:
            if t > since and (not pid or pid == p):
                return t, kind
        return None

    def _finish(self, changed: bool, t=None, kind: str = "") -> None:
        w, self.waiter = self.waiter, None
        if w is None:
            return
        rid, since, _pid, src = w
        if src is not None and changed:
            _safe(lambda: GLib.source_remove(src))
        if self.reply is not None:
            self.reply({"id": rid, "ok": True, "changed": changed, "t": t, "kind": kind})


_WATCH = None


def _watch():
    global _WATCH
    if _WATCH is None:
        _WATCH = _Watch()
    return _WATCH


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
    if cmd == "elements":
        resp = elements(
            pid=req.get("pid"),
            app=req.get("app"),
            title=req.get("title"),
            max_elements=int(req.get("max_elements", 1000)),
            max_depth=int(req.get("max_depth", 60)),
            budget_ms=int(req.get("budget_ms", 400)),
            method=str(req.get("method", "auto")),
        )
        if req.get("watch") and _LOOP is not None:
            resp["watching"] = _watch().start()
        return resp
    if cmd == "el_act":
        return el_act(str(req.get("key", "")), str(req.get("action", "")), str(req.get("role", "")),
                      str(req.get("name", "")), req.get("rect"), req.get("text"))
    if cmd == "watch":
        if _LOOP is None:
            return {"ok": False, "error": "events need the GLib server"}
        return {"ok": _watch().start()}
    return {"ok": False, "error": f"unknown cmd {cmd!r}"}


def _wait_change(req: dict, reply) -> dict | None:
    """Answer now if a matching event is logged, else park until one arrives or time runs out."""
    if _LOOP is None or Atspi is None:
        return {"ok": False, "error": "events need the GLib server"}
    w = _watch()
    if not w.start():
        return {"ok": False, "error": "could not subscribe to accessibility events"}
    since = float(req.get("since", 0.0))
    pid = req.get("pid")
    hit = w.find(since, pid)
    if hit is not None:
        return {"ok": True, "changed": True, "t": hit[0], "kind": hit[1]}
    if w.waiter is not None:
        w._finish(False)
    timeout_ms = max(10, min(int(req.get("timeout_ms", 1000)), 10000))
    rid = req.get("id")

    def on_timeout():
        if w.waiter is not None and w.waiter[0] == rid:
            w._finish(False)
        return False

    w.reply = reply
    w.waiter = (rid, since, pid, None)
    src = GLib.timeout_add(timeout_ms, on_timeout)
    w.waiter = (rid, since, pid, src)
    return None


_LOOP = None


def _respond(out, resp: dict) -> None:
    out.write(json.dumps(resp) + "\n")
    out.flush()


def _dispatch(line: str, out) -> None:
    line = line.strip()
    if not line:
        return
    try:
        req = json.loads(line)
    except Exception as e:
        _respond(out, {"ok": False, "error": f"bad json: {e}"})
        return
    try:
        if req.get("cmd") == "wait_change":
            resp = _wait_change(req, lambda r: _respond(out, r))
            if resp is None:
                return  # answered later from the event loop
        else:
            resp = handle(req)
    except Exception as e:  # never die
        resp = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    resp["id"] = req.get("id")
    _respond(out, resp)


def serve() -> None:
    """JSON-lines server. With GLib it runs a main loop so accessibility events get delivered."""
    global _LOOP
    out = sys.stdout
    if GLib is None or Atspi is None:
        for line in sys.stdin:
            _dispatch(line, out)
        return
    import os

    fd = sys.stdin.fileno()
    buf = bytearray()
    _LOOP = GLib.MainLoop()

    def on_input(_fd, cond):
        if cond & (GLib.IOCondition.HUP | GLib.IOCondition.ERR):
            chunk = b""
        else:
            chunk = os.read(fd, 1 << 16)
        if not chunk:
            if buf:
                _dispatch(buf.decode("utf-8", "replace"), out)
            _LOOP.quit()
            return False
        buf.extend(chunk)
        while b"\n" in buf:
            i = buf.index(b"\n")
            line = bytes(buf[:i]).decode("utf-8", "replace")
            del buf[:i + 1]
            _dispatch(line, out)
        return True

    GLib.io_add_watch(fd, GLib.PRIORITY_DEFAULT, GLib.IOCondition.IN | GLib.IOCondition.HUP | GLib.IOCondition.ERR, on_input)
    _LOOP.run()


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
