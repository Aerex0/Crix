"""The helper's element commands, run against fake accessibles (no D-Bus, no gi)."""

from __future__ import annotations

import importlib.util
import io
import json
import types

import pytest

from incanta.perception.atspi import HELPER_PATH


def _set_contents(o, t):
    o.did.append(("set", t))
    if not getattr(o, "stubborn", False):  # a stubborn field keeps its old text
        o.text = t
    return True


def _insert(o, pos, t, n):
    o.did.append(("insert", pos, t))
    o.text = (o.text or "")[:pos] + t + (o.text or "")[pos:]
    return True


def _delete(o, a, b):
    o.did.append(("delete", a, b))
    o.text = (o.text or "")[:a] + (o.text or "")[b:]
    return True


@pytest.fixture
def h(monkeypatch):
    spec = importlib.util.spec_from_file_location("atspi_helper_under_test", HELPER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fake = types.SimpleNamespace(
        CoordType=types.SimpleNamespace(SCREEN=0, WINDOW=1),
        Action=types.SimpleNamespace(
            get_n_actions=lambda o: len(o.actions),
            get_action_name=lambda o, i: o.actions[i],
            do_action=lambda o, i: o.did.append(o.actions[i]) or True,
        ),
        Component=types.SimpleNamespace(grab_focus=lambda o: o.did.append("focus") or True),
        EditableText=types.SimpleNamespace(
            set_text_contents=_set_contents,
            insert_text=_insert,
            delete_text=_delete,
        ),
        Text=types.SimpleNamespace(
            get_character_count=lambda o: len(o.text or ""),
            get_text=lambda o, a, b: (o.text or "")[a:b],
            get_caret_offset=lambda o: 2,
        ),
    )
    monkeypatch.setattr(mod, "Atspi", fake)
    return mod


class St:
    def __init__(self, nick):
        self.value_nick = nick


class Acc:
    def __init__(self, role, name, rect, states=("showing", "visible", "enabled", "sensitive"), path="/a/1",
                 actions=("click",), text=None, editable=False, children=()):
        self.role, self.name, self.rect, self.states = role, name, list(rect), list(states)
        self.path, self.actions, self.text, self.editable, self.children = path, list(actions), text, editable, list(children)
        self.did: list = []

    def get_role_name(self):
        return self.role

    def get_name(self):
        return self.name

    def get_description(self):
        return ""

    def get_state_set(self):
        return types.SimpleNamespace(get_states=lambda: [St(s) for s in self.states])

    def get_extents(self, coord):
        x, y, w, hh = self.rect
        return types.SimpleNamespace(x=x, y=y, width=w, height=hh)

    def get_child_count(self):
        return len(self.children)

    def get_child_at_index(self, i):
        return self.children[i]

    def get_action_iface(self):
        return self if self.actions else None

    def get_component_iface(self):
        return self

    def get_editable_text_iface(self):
        return self if self.editable else None

    def get_text_iface(self):
        return self if self.text is not None else None

    def get_value_iface(self):
        return None


def test_visible_and_same_rect(h):
    clip = [0, 0, 800, 600]
    assert h._visible_in([10, 10, 50, 20], clip)
    assert not h._visible_in([10, 5000, 50, 20], clip)
    assert not h._visible_in([-(2 ** 31), -(2 ** 31), 72, 21], clip)  # GTK3's "nowhere" rows
    assert not h._visible_in([10, 10, 0, 20], clip)
    assert h._same_rect([10, 10, 50, 20], [12, 9, 50, 20]) and not h._same_rect([10, 10, 50, 20], [30, 10, 50, 20])


def test_record_drops_secrets_hidden_and_static_text(h):
    clip = [0, 0, 800, 600]
    ok = Acc("push button", "Send", (10, 10, 50, 20), path="/a/7")
    rec = h._el_record(ok, 42, "push button", clip, "")
    assert rec == {"k": "42:/a/7", "r": "push button", "n": "Send", "s": ["enabled", "sensitive"], "b": [10, 10, 50, 20]}
    assert h._el_handles["42:/a/7"] is ok
    assert h._el_record(Acc("password text", "pw", (0, 0, 9, 9)), 42, "password text", clip, "") is None
    assert h._el_record(Acc("push button", "x", (0, 0, 9, 9), states=("enabled",)), 42, "push button", clip, "") is None
    assert h._el_record(Acc("text", "static", (0, 0, 9, 9)), 42, "text", clip, "") is None
    field = Acc("text", "To", (0, 30, 200, 20), states=("showing", "editable", "enabled"), text="ana", path="/a/8")
    assert h._el_record(field, 42, "text", clip, "dialog")["v"] == "ana"
    assert h._el_record(field, 42, "text", clip, "dialog")["l"] == "dialog"


def test_walk_skips_password_subtrees_and_hidden(h):
    secret_child = Acc("push button", "Reveal", (0, 0, 9, 9))
    tree = Acc("frame", "W", (0, 0, 800, 600), children=[
        Acc("password text", "pw", (0, 0, 9, 9), children=[secret_child]),
        Acc("panel", "", (0, 0, 9, 9), states=("visible",), children=[Acc("push button", "Hidden", (0, 0, 9, 9))]),
        Acc("panel", "", (0, 0, 9, 9), children=[Acc("push button", "Shown", (0, 0, 9, 9))]),
    ])
    nodes, cut = h._walk_matches(tree, 100, 10, 1.0)
    assert [n.name for n in nodes] == ["Shown"] and not cut


def test_el_act_rechecks_target(h):
    btn = Acc("push button", "Send", (10, 10, 50, 20), path="/a/7")
    h._el_handles["42:/a/7"] = btn
    base = {"role": "push button", "name": "Send", "rect": [10, 10, 50, 20]}
    assert h.el_act("42:/a/7", "press", **base) == {"ok": True, "method": "action:click"}
    assert btn.did == ["click"]

    btn.name = "Sent"
    r = h.el_act("42:/a/7", "press", **base)
    assert r["error"] == "stale_target" and "Sent" in r["detail"]
    btn.name = "Send"
    btn.rect = [10, 200, 50, 20]
    assert h.el_act("42:/a/7", "press", **base)["error"] == "stale_target"
    btn.rect = [10, 10, 50, 20]
    btn.states = ["showing", "visible"]
    assert h.el_act("42:/a/7", "press", **base)["error"] == "disabled"
    btn.states = ["enabled", "visible"]
    assert h.el_act("42:/a/7", "press", **base)["error"] == "stale_target"  # no longer showing
    assert h.el_act("42:/gone", "press", **base)["error"] == "stale_target"
    assert btn.did == ["click"]  # nothing ran after the first press


def test_el_act_text_and_focus(h):
    field = Acc("text", "To", (0, 30, 200, 20), states=("showing", "editable", "enabled"), text="ana", editable=True, actions=())
    h._el_handles["42:/f"] = field
    base = {"role": "text", "name": "To", "rect": [0, 30, 200, 20]}
    assert h.el_act("42:/f", "set", text="bo", **base)["ok"]
    assert h.el_act("42:/f", "type", text="!", **base)["method"] == "insert_text"
    assert h.el_act("42:/f", "focus", **base)["ok"]
    assert ("set", "bo") in field.did and ("insert", 2, "!") in field.did
    assert h.el_act("42:/f", "explode", **base)["error"] == "bad_action"
    field.role = "password text"
    assert h.el_act("42:/f", "set", text="x", **dict(base, role="password text"))["error"] == "refused"


def test_set_text_replaces_everything_when_the_first_try_leaves_old_text(h):
    field = Acc("text", "Location", (0, 0, 200, 20), states=("showing", "editable", "enabled"),
                text="/home/aerex/", editable=True, actions=())
    field.stubborn = True
    res = h.act_obj(field, "set_text", "/home/aerex/Documents")
    assert res == {"ok": True, "method": "insert_text"}
    assert field.text == "/home/aerex/Documents"
    assert ("delete", 0, 12) in field.did


def test_set_text_reports_failure_when_the_text_never_matches(h):
    field = Acc("text", "Location", (0, 0, 200, 20), states=("showing", "editable", "enabled"),
                text="old", editable=True, actions=())
    field.stubborn = True
    h.Atspi.EditableText.insert_text = lambda o, pos, t, n: True  # accepts the call, changes nothing
    res = h.act_obj(field, "set_text", "new")
    assert res["ok"] is False and "exactly" in res["error"]


def test_watch_log_and_waiter(h):
    w = h._Watch()
    replies = []
    w.reply = replies.append
    w.log.extend([(10.0, 1, "object:text-changed"), (11.0, 2, "object:state-changed:focused")])
    assert w.find(10.5, None) == (11.0, "object:state-changed:focused")
    assert w.find(9.0, 2) == (11.0, "object:state-changed:focused")
    assert w.find(11.0, None) is None
    w.waiter = (7, 12.0, 2, None)
    ev = types.SimpleNamespace(type="object:children-changed:add",
                               source=types.SimpleNamespace(get_process_id=lambda: 3))
    w._on_event(ev)  # another app: ignored
    assert replies == [] and w.waiter is not None
    ev.source = types.SimpleNamespace(get_process_id=lambda: 2)
    w._on_event(ev)
    assert replies[0]["id"] == 7 and replies[0]["changed"] is True and replies[0]["kind"] == "object:children-changed:add"
    assert w.waiter is None


def test_plain_server_answers_without_glib(h, monkeypatch):
    out = io.StringIO()
    monkeypatch.setattr(h, "_LOOP", None)
    h._dispatch(json.dumps({"id": 3, "cmd": "wait_change", "since": 0}), out)
    h._dispatch("not json", out)
    lines = [json.loads(x) for x in out.getvalue().splitlines()]
    assert lines[0]["id"] == 3 and not lines[0]["ok"] and "GLib" in lines[0]["error"]
    assert not lines[1]["ok"] and "bad json" in lines[1]["error"]
