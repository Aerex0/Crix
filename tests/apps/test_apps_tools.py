"""App automation tools with a fake DevTools browser, fake /proc and fake busctl."""

from __future__ import annotations

import json

import pytest

import incanta.tools.apps as apps
from incanta.core.context import ToolContext
from incanta.core.events import EventBus
from incanta.core.tools import REGISTRY


class FakeBrowser:
    def __init__(self) -> None:
        self.tabs = [
            {"id": "T1", "type": "page", "title": "Inbox - Mail", "url": "https://mail.example.com/", "webSocketDebuggerUrl": "ws://x/T1"},
            {"id": "T2", "type": "page", "title": "Docs", "url": "https://docs.example.org/", "webSocketDebuggerUrl": "ws://x/T2"},
            {"id": "W", "type": "service_worker", "title": "sw", "url": "x"},
        ]
        self.http: list[tuple[str, str]] = []
        self.scripts: list[tuple[str, dict]] = []
        self.page = {"Compose": "button", "Send": "button", "Search": "field"}

    async def http_json(self, url: str, method: str = "GET", timeout: float = 0.6):
        self.http.append((method, url))
        if url.endswith("/json/version"):
            return {"Browser": "Brave/1.0", "webSocketDebuggerUrl": "ws://x/browser"}
        if url.endswith("/json/list"):
            return self.tabs
        return {}

    async def ws_evaluate(self, ws: str, expr: str, timeout: float = 4.0):
        if "innerText" in expr and "candidates" not in expr:
            return {"title": "Inbox", "url": "https://mail.example.com/", "text": "Hello"}
        args = json.loads(expr[expr.rindex("})(") + 3: expr.rindex(")")])
        self.scripts.append((ws, args))
        label = args["label"]
        if args["kind"] == "field" and label == "Password":
            return {"ok": False, "password": True, "name": "Password"}
        if label in self.page and (self.page[label] == "field") == (args["kind"] == "field"):
            return {"ok": True, "name": label, "tag": "button"}
        return {"ok": False, "candidates": list(self.page)}


@pytest.fixture
def browser(monkeypatch):
    fb = FakeBrowser()
    monkeypatch.setattr(apps, "http_json", fb.http_json)
    monkeypatch.setattr(apps, "ws_evaluate", fb.ws_evaluate)
    monkeypatch.setattr(apps, "candidate_ports", lambda: [9333])
    monkeypatch.setattr(apps, "_probe_cache", None)
    return fb


@pytest.fixture
def no_browser(monkeypatch):
    async def refuse(url, method="GET", timeout=0.6):
        raise OSError("connection refused")

    monkeypatch.setattr(apps, "http_json", refuse)
    monkeypatch.setattr(apps, "candidate_ports", lambda: [9222])
    monkeypatch.setattr(apps, "_probe_cache", None)
    monkeypatch.setattr(apps, "running_browsers", lambda proc=None: ["brave"])


def ctx(**kw) -> ToolContext:
    kw.setdefault("mode", "trusted")
    kw.setdefault("bus", EventBus())
    return ToolContext(**kw)


async def call(name, args, c=None):
    return await REGISTRY.call(name, args, c or ctx())


def test_tools_registered():
    for name in ("browser_status", "browser_tabs", "browser_open", "browser_switch_tab", "browser_close_tab",
                 "browser_read_page", "browser_click", "browser_fill", "open_uri", "app_interfaces", "plan_route"):
        spec = REGISTRY.get(name)
        assert spec is not None and spec.category == "apps", name


async def test_status_without_port_gives_hint(no_browser):
    res = await call("browser_status", {})
    assert res.ok and "--remote-debugging-port=9222" in res.output and "brave-flags.conf" in res.output
    assert res.data["port"] is None


async def test_status_and_tabs(browser):
    res = await call("browser_status", {})
    assert "Brave/1.0" in res.output and "2 tabs" in res.output
    res = await call("browser_tabs", {})
    assert res.output.splitlines()[0].startswith("1. Inbox - Mail")
    assert len(res.data) == 2


async def test_open_switch_close(browser):
    c = ctx()
    posted = []
    c.bus.subscribe(lambda ev: posted.append(ev.data["how"]), {"input_posted"})
    assert (await call("browser_open", {"url": "example.com/a b"}, c)).ok
    assert browser.http[-1][0] == "PUT" and "/json/new?https://example.com/a%20b" in browser.http[-1][1]
    assert (await call("browser_switch_tab", {"query": "docs"}, c)).output == "Switched to Docs."
    assert browser.http[-1][1].endswith("/json/activate/T2")
    assert (await call("browser_close_tab", {"query": "mail.example"}, c)).ok
    assert browser.http[-1][1].endswith("/json/close/T1")
    assert posted == ["cdp", "cdp", "cdp"]
    res = await call("browser_switch_tab", {"query": "nothing"}, c)
    assert not res.ok


async def test_open_rejects_other_schemes(browser):
    res = await call("browser_open", {"url": "javascript:alert(1)"})
    assert not res.ok


async def test_read_page(browser):
    res = await call("browser_read_page", {})
    assert res.ok and "Hello" in res.output


async def test_click_by_label(browser):
    res = await call("browser_click", {"label": "Compose"})
    assert res.ok and res.output == 'Clicked "Compose".'
    assert [a["act"] for _, a in browser.scripts] == [False, True]


async def test_click_missing_lists_candidates(browser):
    res = await call("browser_click", {"label": "Archive"})
    assert not res.ok and "Compose" in res.output
    assert len(browser.scripts) == 1


async def test_risky_label_confirms(browser):
    asked = []

    async def deny(prompt, risk):
        asked.append(prompt)
        return False

    res = await call("browser_click", {"label": "Send"}, ctx(confirm_fn=deny))
    assert asked and "Send" in asked[0]
    assert not res.ok and res.output.startswith("Cancelled")
    assert [a["act"] for _, a in browser.scripts] == [False]  # never clicked


async def test_fill_and_submit(browser):
    asked = []

    async def yes(prompt, risk):
        asked.append(prompt)
        return True

    res = await call("browser_fill", {"text": "flights", "field": "Search"}, ctx(mode="normal", confirm_fn=yes))
    assert res.ok and not asked
    res = await call("browser_fill", {"text": "flights", "field": "Search", "submit": True}, ctx(mode="normal", confirm_fn=yes))
    assert res.ok and asked and "submitted" in res.output
    assert browser.scripts[-1][1]["submit"] is True


async def test_fill_refuses_password(browser):
    res = await call("browser_fill", {"text": "hunter2", "field": "Password"})
    assert not res.ok and "password" in res.output.lower()
    assert all(not a["act"] for _, a in browser.scripts)


async def test_tools_need_endpoint(no_browser):
    res = await call("browser_tabs", {})
    assert not res.ok and "remote debugging" in res.output


def test_script_args_are_json_encoded():
    js = apps._script({"label": "\"); alert(1); (\"", "kind": "click", "act": False})
    tail = js[js.rindex("})(") + 3:]
    assert json.loads(tail[: tail.rindex(")")])["label"] == "\"); alert(1); (\""


def test_ports_from_processes(tmp_path):
    for pid, cmd in (("100", [b"/usr/lib/brave/brave", b"--remote-debugging-port=9333"]),
                     ("101", [b"/usr/bin/python", b"--remote-debugging-port=7777"]),
                     ("102", [b"/opt/google/chrome/chrome", b"--type=renderer"]),
                     ("self", [b"x"])):
        d = tmp_path / pid
        d.mkdir()
        (d / "cmdline").write_bytes(b"\0".join(cmd) + b"\0")
    assert apps.ports_from_processes(tmp_path) == [9333]


def test_ports_from_profiles(tmp_path):
    d = tmp_path / "BraveSoftware/Brave-Browser"
    d.mkdir(parents=True)
    (d / "DevToolsActivePort").write_text("9444\n/devtools/browser/abc\n")
    assert apps.ports_from_profiles(tmp_path) == [9444]


def test_running_browsers(tmp_path):
    for pid, comm in (("1", "brave\n"), ("2", "bash\n"), ("3", "chromium\n")):
        (tmp_path / pid).mkdir()
        (tmp_path / pid / "comm").write_text(comm)
    assert apps.running_browsers(tmp_path) == ["brave", "chromium"]


@pytest.mark.parametrize("uri", ["spotify:collection:tracks", "obsidian://open?vault=Notes", "mailto:a@b.c",
                                 "vscode://file/home/x.py:3", "https://example.com"])
def test_check_uri_allows(uri):
    assert apps.check_uri(uri) == uri


@pytest.mark.parametrize("uri", ["javascript:alert(1)", "smb://host/share", "file:///usr/share/applications/evil.desktop",
                                 "notaurl", "file:///tmp/x.sh"])
def test_check_uri_rejects(uri):
    with pytest.raises(ValueError):
        apps.check_uri(uri)


async def test_open_uri_spawns_xdg_open(monkeypatch):
    from incanta.system import _util

    spawned = []
    monkeypatch.setattr(_util, "which", lambda n: f"/usr/bin/{n}")
    monkeypatch.setattr(_util, "spawn", lambda argv, env=None: spawned.append(argv) or 1)
    res = await call("open_uri", {"uri": "spotify:collection:tracks"})
    assert res.ok and spawned == [["/usr/bin/xdg-open", "spotify:collection:tracks"]]


BUSCTL = """org.freedesktop.FileManager1               - -     -   (activatable) -  -
:1.8                                    2001 mpris-proxy aerex :1.8 user@1000.service - -
org.freedesktop.portal.Desktop          2100 xdg-desktop-por aerex :1.20 user@1000.service - -
org.mpris.MediaPlayer2.brave.instance5943 5943 brave aerex :1.90 session-1.scope - -
org.mpris.MediaPlayer2.playerctld        2200 playerctld aerex :1.21 user@1000.service - -
org.kde.baloo                             2300 baloo aerex :1.30 user@1000.service - -
"""


def test_describe_bus_names():
    names = apps.parse_busctl_names(BUSCTL)
    assert ":1.8" not in names and "org.kde.baloo" in names
    lines = apps.describe_bus_names(names)
    assert any(x.startswith("file manager") for x in lines)
    assert "media player brave (media_control, now_playing)" in lines
    assert "media player playerctld (media_control, now_playing)" in lines
    assert any("portals" in x for x in lines)
    assert any("Baloo" in x for x in lines)


async def test_app_interfaces(monkeypatch, no_browser):
    async def names():
        return apps.parse_busctl_names(BUSCTL)

    async def handlers(schemes=apps.SAFE_SCHEMES):
        return {"spotify": "spotify.desktop", "mailto": "thunderbird.desktop"}

    async def uno():
        return True

    monkeypatch.setattr(apps, "bus_names", names)
    monkeypatch.setattr(apps, "scheme_handlers", handlers)
    monkeypatch.setattr(apps, "uno_available", uno)
    res = await call("app_interfaces", {})
    assert res.ok
    assert "browser DevTools: off" in res.output
    assert "spotify → spotify" in res.output and "UNO): available" in res.output


def test_plan_route_tool():
    out = REGISTRY.get("plan_route").func("press the blue thing")
    assert out.startswith("Try in this order:") and "accessibility" in out


async def test_gate_uses_shared_safety_gate(monkeypatch, browser):
    import sys
    import types

    from incanta.core.tools import PermissionDenied

    fake = types.ModuleType("incanta.safety.gate")
    fake.check = lambda call, ctx, target: types.SimpleNamespace(action="deny", reason="nope")
    monkeypatch.setitem(sys.modules, "incanta.safety.gate", fake)
    import incanta.safety as safety_pkg

    monkeypatch.setattr(safety_pkg, "gate", fake, raising=False)
    with pytest.raises(PermissionDenied):
        await apps._gate(ctx(), "Compose", "browser_click", apps.Risk.LOW)


def test_running_browsers_skips_helpers(tmp_path):
    (tmp_path / "9").mkdir()
    (tmp_path / "9" / "comm").write_text("chrome_crashpad\n")
    assert apps.running_browsers(tmp_path) == []
