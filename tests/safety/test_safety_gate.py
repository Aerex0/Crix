"""Rules of the safety gate, one at a time."""

import pytest

from incanta.core.tools import PermissionDenied, Risk
from incanta.safety import gate
from incanta.safety.gate import ToolCall, check, parse_keys

from conftest import Cmd, El, Table


def test_parse_keys_normalizes_aliases():
    assert parse_keys("Control+Shift+Del Enter") == (frozenset({"ctrl", "shift", "delete"}), frozenset({"return"}))
    assert parse_keys(["super+Q"]) == (frozenset({"super", "q"}),)
    assert parse_keys("ctrl++") == (frozenset({"ctrl", "+"}),)


@pytest.mark.parametrize("keys", ["ctrl+w", "ctrl+q", "alt+F4", "ctrl+shift+w", "super+c", "super+m", "super+l",
                                  "ctrl+alt+Delete"])
def test_close_and_session_combos_confirm_on_hyprland(make_ctx, keys):
    v = check(Cmd("key", {"keys": keys}), make_ctx("trusted"))
    assert v.needs_confirm and v.rule == "close"


def test_desktop_specific_combos(make_ctx):
    assert check(Cmd("key", {"keys": "super+shift+e"}), make_ctx(desktop="sway")).needs_confirm
    assert check(Cmd("key", {"keys": "super+shift+e"}), make_ctx(desktop="gnome")).allowed


def test_compositor_binds_are_added(make_ctx, monkeypatch):
    monkeypatch.setattr(gate, "compositor_binds", lambda d: {frozenset({"super", "x"})})
    assert check(Cmd("key", {"keys": "super+x"}), make_ctx()).rule == "close"


def test_hyprctl_bind_parsing(monkeypatch):
    import json
    import subprocess
    import types

    monkeypatch.undo()  # drop the autouse stub so the real reader runs
    real = gate
    binds = [{"modmask": 64, "key": "Q", "dispatcher": "HL.Dispatcher(close)", "arg": "", "mouse": False},
             {"modmask": 65, "key": "Comma", "dispatcher": "exec", "arg": "hyprlock", "mouse": False},
             {"modmask": 64, "key": "Return", "dispatcher": "exec", "arg": "foot", "mouse": False}]
    monkeypatch.setattr(real.shutil, "which", lambda n: "/usr/bin/hyprctl")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: types.SimpleNamespace(stdout=json.dumps(binds)))
    real._BIND_CACHE.clear()
    got = real.compositor_binds("hyprland")
    assert got == {frozenset({"super", "q"}), frozenset({"super", "shift", "comma"})}
    assert real.compositor_binds("gnome") == set()
    real._BIND_CACHE.clear()


def test_shift_delete_is_high(make_ctx):
    v = check(Cmd("key", {"keys": "shift+Delete"}), make_ctx("trusted"))
    assert v.needs_confirm and v.risk == Risk.HIGH


def test_delete_key_in_file_manager_confirms_but_not_in_a_text_field(make_ctx):
    files = El(1, "table cell", "report.pdf", app="org.gnome.Nautilus")
    field = El(2, "entry", "Name", app="org.gnome.Nautilus")
    assert check(Cmd("key", {"keys": "Delete"}), make_ctx(), files).needs_confirm
    assert check(Cmd("key", {"keys": "Delete"}), make_ctx(), field).allowed
    assert check(Cmd("key", {"keys": "Delete"}), make_ctx(), El(3, "text", "", app="gedit")).allowed


def test_send_shortcuts(make_ctx):
    box = El(1, "text", "Reply", app="thunderbird")
    assert check(Cmd("key", {"keys": "ctrl+Return"}), make_ctx(), box).rule == "send"
    assert check(Cmd("key", {"keys": "alt+s"}), make_ctx(), box).rule == "send"


def test_return_in_search_and_address_bars_is_fine(make_ctx):
    assert check(Cmd("key", {"keys": "Return"}), make_ctx(), El(1, "entry", "Search or enter address")).allowed
    assert check(Cmd("key", {"keys": "Return"}), make_ctx(), El(2, "entry", "Search")).allowed


def test_return_in_editor_document_is_fine_but_chatty_area_asks(make_ctx):
    assert check(Cmd("key", {"keys": "Return"}), make_ctx(), El(1, "text", "", app="org.gnome.TextEditor")).allowed
    v = check(Cmd("key", {"keys": "Return"}), make_ctx(), El(2, "text", "Chat input", app="org.gnome.TextEditor"))
    assert v.needs_confirm
    assert check(Cmd("key", {"keys": "Return"}), make_ctx(), El(3, "text", "Editor content", app="code")).allowed
    assert check(Cmd("key", {"keys": "Return"}), make_ctx(), El(4, "text", "Ask Copilot", app="code")).needs_confirm


def test_return_with_unknown_focus_in_chat_app(make_ctx):
    assert check(Cmd("key", {"keys": "Return"}), make_ctx(active_app="discord")).needs_confirm
    assert check(Cmd("key", {"keys": "Return"}), make_ctx(active_app="nautilus")).allowed


def test_space_on_focused_risky_button(make_ctx):
    assert check(Cmd("key", {"keys": "space"}), make_ctx(), El(1, "push button", "Delete")).needs_confirm
    assert check(Cmd("key", {"keys": "space"}), make_ctx(), El(1, "push button", "Play")).allowed


def test_floor_holds_in_trusted_mode(make_ctx):
    v = check(Cmd("press", {"id": 1}), make_ctx("trusted"), El(1, "push button", "Pay now"))
    assert v.needs_confirm and v.rule == "floor" and v.risk == Risk.HIGH


def test_floor_ignores_a_model_risk_score(make_ctx):
    v = check(Cmd("press", {"id": 1, "risk": 0}), make_ctx("trusted"), El(1, "push button", "Submit"))
    assert v.needs_confirm


def test_floor_skips_menus_and_tabs(make_ctx):
    assert check(Cmd("press", {"id": 1}), make_ctx(), El(1, "menu", "Format")).allowed
    assert check(Cmd("press", {"id": 1}), make_ctx(), El(1, "page tab", "Payments")).allowed
    assert check(Cmd("press", {"id": 1}), make_ctx(), El(1, "menu item", "Delete")).needs_confirm


def test_cancel_and_back_never_floor(make_ctx):
    dlg = El(10, "dialog", "Delete everything?", rect=(0, 0, 400, 200), path=(0,))
    cancel = El(11, "push button", "Cancel", rect=(10, 150, 60, 20), path=(0, 1))
    back = El(12, "push button", "Back", rect=(80, 150, 60, 20), path=(0, 2))
    t = Table([dlg, cancel, back])
    assert check(Cmd("press", {"id": 11}), make_ctx(), table=t).allowed
    assert check(Cmd("press", {"id": 12}), make_ctx(), table=t).allowed


def test_dialog_text_only_counts_for_its_own_buttons(make_ctx):
    dlg = El(10, "dialog", "Delete 3 files?", rect=(0, 0, 400, 200), path=(0, 0))
    ok = El(11, "push button", "OK", rect=(10, 150, 60, 20), path=(0, 0, 1))
    other = El(12, "push button", "Refresh", rect=(10, 150, 60, 20), path=(0, 1))
    t = Table([dlg, ok, other])
    assert check(Cmd("press", {"id": 11}), make_ctx(), table=t).rule == "floor.dialog"
    assert check(Cmd("press", {"id": 12}), make_ctx(), table=t).allowed


def test_dialog_warning_without_a_risk_word(make_ctx):
    dlg = El(10, "alert", "Replace file?", rect=(0, 0, 400, 200), path=(0,))
    msg = El(11, "label", "A file named notes.txt already exists.", path=(0, 1))
    yes = El(12, "push button", "Yes", rect=(10, 150, 60, 20), path=(0, 2))
    assert check(Cmd("press", {"id": 12}), make_ctx(), table=Table([dlg, msg, yes])).needs_confirm


def test_plain_press_follows_mode(make_ctx):
    el = El(1, "push button", "Bold")
    assert check(Cmd("press", {"id": 1}), make_ctx("normal"), el).allowed
    assert check(Cmd("press", {"id": 1}), make_ctx("careful"), el).needs_confirm


def test_fast_path_for_plain_typing(make_ctx):
    v = check(Cmd("type", {"id": 1, "text": "flights to Lisbon"}), make_ctx(), El(1, "entry", "Where to?"))
    assert v.allowed and v.rule == "fast"


@pytest.mark.parametrize("el,text", [
    (El(1, "entry", ""), "hello"),                         # unnamed field
    (El(1, "entry", "Card number"), "4111 1111"),          # payment field
    (El(1, "entry", "Message"), "hi\nthere"),              # line break
    (El(1, "entry", "Name"), "a\x1b[2Jb"),                 # control characters
])
def test_fast_path_refuses(make_ctx, el, text):
    assert check(Cmd("type", {"id": 1, "text": text}), make_ctx(), el).rule != "fast"


def test_fast_path_never_overrides_careful_mode(make_ctx):
    v = check(Cmd("type", {"id": 1, "text": "x"}), make_ctx("careful"), El(1, "entry", "Title"))
    assert v.needs_confirm


def test_password_field_typing_asks_high(make_ctx):
    v = check(Cmd("type", {"id": 1, "text": "hunter2"}), make_ctx("trusted"), El(1, "password text", "Password"))
    assert v.needs_confirm and v.risk == Risk.HIGH and v.rule == "credential"


@pytest.mark.parametrize("text", [
    "sk-or-v1-0123456789abcdef0123456789abcdef",
    "AIzaSyA0123456789abcdefghijklmnopqrstuv",
    "ghp_0123456789abcdefghijklmnopqrstuvwxyz",
    "-----BEGIN OPENSSH PRIVATE KEY-----",
])
def test_typing_secrets_is_denied(make_ctx, text):
    v = check(Cmd("type", {"id": 1, "text": f"my key is {text}"}), make_ctx("trusted"), El(1, "entry", "Notes"))
    assert v.denied and v.rule == "secret"
    assert text not in v.reason


def test_typing_an_env_secret_value_is_denied(make_ctx, monkeypatch):
    monkeypatch.setenv("SOMESERVICE_TOKEN", "plainlookingvalue123")
    v = check(Cmd("type", {"text": "plainlookingvalue123"}), make_ctx(), El(1, "entry", "Notes"))
    assert v.denied and "SOMESERVICE_TOKEN" in v.reason and "plainlookingvalue123" not in v.reason


def test_terminal_detection_by_role_app_and_name(make_ctx):
    ctx = make_ctx()
    for el in (El(1, "terminal", ""), El(1, "text", "", app="kitty"), El(1, "text", "Terminal 1", app="code")):
        assert check(Cmd("type", {"text": "rm -rf /\n"}), ctx, el).denied


def test_terminal_medium_text_confirms_only_when_run(make_ctx):
    term = El(1, "terminal", "", app="foot")
    assert check(Cmd("type", {"text": "cp a b"}), make_ctx(), term).allowed
    v = check(Cmd("type", {"text": "cp a b\n"}), make_ctx(), term)
    assert v.needs_confirm and v.rule == "terminal"
    assert check(Cmd("type", {"text": "git status\n"}), make_ctx(), term).allowed


def test_terminal_line_is_judged_whole_on_return(make_ctx):
    ctx, term = make_ctx(), El(1, "terminal", "", app="foot")
    assert check(Cmd("type", {"text": "cp notes.txt "}), ctx, term).allowed
    assert check(Cmd("type", {"text": "/tmp/x"}), ctx, term).allowed
    v = check(Cmd("key", {"keys": "Return"}), ctx, term)
    assert v.needs_confirm and "cp notes.txt /tmp/x" in v.reason
    # ctrl+u clears the line, so Return afterwards has nothing to run
    check(Cmd("key", {"keys": "ctrl+u"}), ctx, term)
    assert check(Cmd("key", {"keys": "Return"}), ctx, term).allowed


def test_run_command_tool(make_ctx):
    assert check(ToolCall("run_command", {"command": "ls"}), make_ctx()).allowed
    v = check(ToolCall("run_command", {"command": "rm notes.txt"}), make_ctx())
    assert v.needs_confirm and v.risk == Risk.HIGH
    assert check(ToolCall("run_command", {"command": "dd if=/dev/zero of=/dev/sda"}), make_ctx()).denied
    assert check(ToolCall("run_command", {"command": ":(){ :|:& };:"}), make_ctx()).denied


def test_ui_tools_map_onto_steps(make_ctx):
    ctx = make_ctx(focused_element=El(1, "entry", "Message", app="slack"))
    assert check(ToolCall("type_text", {"text": "hi", "submit": True}), ctx).rule == "send"
    assert check(ToolCall("press_keys", {"keys": "ctrl+q"}), ctx).rule == "close"
    assert check(ToolCall("click_element", {"description": "Delete account"}), ctx).needs_confirm
    assert check(ToolCall("type_into", {"field_description": "Password", "text": "x"}), ctx).needs_confirm


def test_unknown_tools_default_to_medium(make_ctx):
    assert check(ToolCall("no_such_tool", {}), make_ctx("normal")).needs_confirm
    assert check(ToolCall("no_such_tool", {}), make_ctx("trusted")).allowed


def test_registry_risk_is_used(make_ctx):
    import incanta.tools.basics  # noqa: F401  registers SAFE tools

    assert check(ToolCall("calculate", {"expression": "1+1"}), make_ctx("careful")).allowed


def test_call_lines_and_dicts(make_ctx):
    assert check(Cmd("call", {"tool": "delete_file", "args": {"targets": ["it"]}}), make_ctx()).denied
    assert check({"name": "run_command", "args": {"command": "rm -rf ~"}}, make_ctx()).denied


def test_positional_args(make_ctx):
    t = Table([El(4, "push button", "Send", rect=(0, 0, 50, 20))])
    assert check(Cmd("press", ["#4"]), make_ctx(), table=t).needs_confirm
    assert check(Cmd("click", [10, 10]), make_ctx(), table=t).needs_confirm
    assert check(Cmd("key", ["ctrl+w"]), make_ctx()).needs_confirm


def test_safe_verbs(make_ctx):
    for verb in ("scroll", "wait", "done"):
        assert check(Cmd(verb, {}), make_ctx("careful")).allowed


def test_table_from_ctx_state(make_ctx):
    t = Table([El(3, "push button", "Publish", rect=(0, 0, 10, 10))])
    assert check(Cmd("press", {"id": 3}), make_ctx(element_table=t)).needs_confirm


def test_gate_is_fast(make_ctx):
    import time

    ctx = make_ctx()
    t = Table([El(i, "push button", f"Item {i}", rect=(i * 10, 0, 10, 10), path=(0, i)) for i in range(80)])
    t0 = time.perf_counter()
    for i in range(500):
        check(Cmd("press", {"id": i % 80}), ctx, table=t)
    assert (time.perf_counter() - t0) / 500 < 0.002


# -- enforce -----------------------------------------------------------------

async def test_enforce_deny_raises_without_asking(make_ctx):
    asked = []

    async def confirm_fn(p, r):
        asked.append(p)
        return True

    ctx = make_ctx()
    ctx.confirm_fn = confirm_fn
    with pytest.raises(PermissionDenied):
        await gate.gate(Cmd("type", {"text": "rm -rf ~\n"}), ctx, El(1, "terminal", ""))
    assert asked == []


async def test_enforce_confirm_uses_ctx_confirm_for_text_origins(make_ctx):
    answers = iter([False, True])

    async def confirm_fn(p, r):
        return next(answers)

    ctx = make_ctx()
    ctx.confirm_fn = confirm_fn
    send = El(1, "push button", "Send")
    with pytest.raises(PermissionDenied):
        await gate.gate(Cmd("press", {"id": 1}), ctx, send)
    v = await gate.gate(Cmd("press", {"id": 1}), ctx, send)
    assert v.needs_confirm


async def test_enforce_uses_a_countdown_for_voice(make_ctx, monkeypatch):
    from incanta.core import confirm as confirm_mod

    ctx = make_ctx("trusted")
    ctx.origin = "voice"
    seen = []
    ctx.bus.subscribe(lambda ev: seen.append(ev), {"confirm_countdown", "confirm_result"})
    monkeypatch.setattr(gate, "_cfg", lambda key, default: 0.01 if key == "safety.countdown.seconds" else default)
    v = check(Cmd("press", {"id": 1}), ctx, El(1, "push button", "Send"))
    await gate.enforce(v, ctx)  # medium + trusted: proceeds on timeout
    assert [e.kind for e in seen] == ["confirm_countdown", "confirm_result"]
    assert seen[1].data["how"] == "timeout" and seen[1].data["approved"]
    v = check(Cmd("press", {"id": 1}), ctx, El(1, "push button", "Delete forever"))
    with pytest.raises(PermissionDenied):
        await gate.enforce(v, ctx)  # high: cancels on timeout
    assert confirm_mod.BROKER.countdown_pending is None


def test_timeout_policy_defaults():
    assert gate.timeout_policy(Risk.HIGH, "trusted") == "cancel"
    assert gate.timeout_policy(Risk.MEDIUM, "trusted") == "proceed"
    assert gate.timeout_policy(Risk.MEDIUM, "normal") == "cancel"
