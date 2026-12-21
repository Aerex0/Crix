import asyncio
from types import SimpleNamespace

from incanta.brain.dispatch import DesktopExecutor, Dispatcher, LineResult, call_tool, check_line
from incanta.brain.lines import LineParser, parse_line
from incanta.core.context import ToolContext
from incanta.core.events import EventBus


class FakeExecutor:
    def __init__(self, fail_on=(), delay=0.0):
        self.ran: list[str] = []
        self.fail_on = set(fail_on)
        self.delay = delay

    def target(self, cmd):
        return cmd.args.get("element")

    async def execute(self, cmd, ctx):
        if self.delay:
            await asyncio.sleep(self.delay)
        self.ran.append(cmd.raw)
        if cmd.raw in self.fail_on:
            return LineResult(False, "boom")
        return LineResult(True, "")


def events(ctx):
    seen = []
    ctx.bus.subscribe(lambda e: seen.append(e), None)
    return seen


def cmds(text, **kw):
    p = LineParser(**kw)
    return p.feed(text) + p.flush()


async def test_lines_run_in_order(ctx):
    ex = FakeExecutor(delay=0.01)
    d = Dispatcher(ctx, ex, turn_id="t1", gate=None)
    for c in cmds("click 1 1\nkey ctrl+l\ntype \"x\"\nwait 1\nkey enter"):
        d.submit(c)
    report = await d.finish()
    assert ex.ran == ["click 1 1", "key ctrl+l", 'type "x"', "key enter"]
    assert [o.ok for o in report.outcomes] == [True] * 4
    assert report.acted and not report.failed


async def test_failure_stops_the_rest_of_the_turn(ctx):
    ex = FakeExecutor(fail_on={"key ctrl+l"})
    d = Dispatcher(ctx, ex, gate=None)
    for c in cmds("click 1 1\nkey ctrl+l\ntype \"x\"\nkey enter"):
        d.submit(c)
    report = await d.finish()
    assert ex.ran == ["click 1 1", "key ctrl+l"]
    assert report.failed and report.stop_reason == "boom"
    assert report.skipped == ['type "x"', "key enter"]
    assert d.stopped
    assert "FAILED: key ctrl+l -> boom" in report.feedback()
    assert d.submit(parse_line("key a")) is False


async def test_rejected_line_stops_and_reports(ctx):
    ex = FakeExecutor()
    d = Dispatcher(ctx, ex, gate=None)
    for c in cmds("click 1 1\nclick the button\nkey enter"):
        d.submit(c)
    report = await d.finish()
    assert ex.ran == ["click 1 1"]
    assert "not understood" in report.outcomes[-1].output


async def test_done_say_inspect_and_events(ctx):
    seen = events(ctx)
    said = []
    ex = FakeExecutor()
    d = Dispatcher(ctx, ex, turn_id="t9", say=said.append, gate=None)
    for c in cmds('say "on it"\ninspect 0 0 100 100\nclick 2 2\ndone "all set"\nclick 3 3'):
        d.submit(c)
    report = await d.finish()
    assert said == ["on it"] and report.done == "all set"
    assert report.inspect == {"x": 0, "y": 0, "w": 100, "h": 100}
    assert ex.ran == ["click 2 2"]
    assert report.skipped == ["click 3 3"]
    kinds = [e.kind for e in seen]
    assert kinds.count("line_dispatched") == 4
    assert kinds.count("input_posted") == 0  # the input layer posts it, not the dispatcher
    assert report.last_input_at is not None
    lined = next(e for e in seen if e.kind == "line_dispatched")
    assert lined.data["turn_id"] == "t9" and "t" in lined.data


async def test_gate_deny_and_confirm(ctx):
    from incanta.safety.gate import Verdict

    asked = []

    async def confirm(prompt, risk):
        asked.append(prompt)
        return False

    ctx.confirm_fn = confirm

    def gate(cmd, ctx, target):
        if cmd.verb == "key":
            return Verdict("deny", "shortcut blocked")
        if cmd.verb == "type":
            return Verdict("confirm", "send a message")
        return Verdict("allow")

    ex = FakeExecutor()
    d = Dispatcher(ctx, ex, gate=gate)
    for c in cmds("click 1 1\nkey ctrl+q"):
        d.submit(c)
    report = await d.finish()
    assert ex.ran == ["click 1 1"] and report.stop_reason == "refused: shortcut blocked"

    d = Dispatcher(ctx, FakeExecutor(), gate=gate)
    d.submit(parse_line('type "hi"'))
    report = await d.finish()
    assert report.stop_reason == "the user declined" and asked


async def test_the_real_gate_always_runs(ctx):
    """No gate argument means the real safety gate, never no gate."""
    asked = []

    async def confirm(prompt, risk):
        asked.append(prompt)
        return False

    ctx.confirm_fn = confirm
    ex = FakeExecutor()
    d = Dispatcher(ctx, ex)
    d.submit(parse_line("key ctrl+alt+delete"))
    report = await d.finish()
    assert ex.ran == [] and report.failed


async def test_background_mode_refuses_pixels_without_a_stop_key():
    ctx = ToolContext(mode="trusted", bus=EventBus())  # default mode: background, no stop key under tests
    ok, why = await check_line(parse_line("click 1 1"), ctx)
    assert not ok and "background" in why
    ok, _ = await check_line(parse_line('say "x"'), ctx)
    assert ok


async def test_dry_run_and_guide_mode_do_not_act(stop_key_bound):
    ctx = ToolContext(mode="trusted", bus=EventBus(), dry_run=True)
    ex = FakeExecutor()
    d = Dispatcher(ctx, ex, gate=None)
    d.submit(parse_line("click 1 1"))
    report = await d.finish()
    assert ex.ran == [] and "[dry-run]" in report.outcomes[0].output

    ctx = ToolContext(mode="trusted", bus=EventBus(), state={"act_mode": "guide"})
    d = Dispatcher(ctx, ex, gate=None)
    d.submit(parse_line("click 1 1"))
    report = await d.finish()
    assert ex.ran == [] and "guide mode" in report.stop_reason


class FakeInput:
    def __init__(self):
        self.log = []

    def click(self, x, y, button="left", count=1):
        self.log.append(("click", x, y, button, count))

    def type_text(self, text):
        self.log.append(("type", text))

    def key(self, combo):
        self.log.append(("key", combo))

    def move(self, x, y):
        self.log.append(("move", x, y))

    def scroll(self, direction, amount):
        self.log.append(("scroll", direction, amount))

    def drag(self, *a):
        self.log.append(("drag", *a))


async def test_desktop_executor_maps_frame_pixels_to_the_screen(ctx, registry):
    frame = SimpleNamespace(scale=0.5, origin=(1920, 0))
    inp = FakeInput()
    table = SimpleNamespace(at=lambda x, y: SimpleNamespace(role="button", name="Send") if (x, y) == (1940, 40) else None,
                            get=lambda i: None)
    ex = DesktopExecutor(frame, table, registry, inp)
    res = await ex.execute(parse_line("click 10 20"), ctx)
    assert inp.log[-1] == ("click", 1940, 40, "left", 1) and res.output == 'on button "Send"'
    assert ex.target(parse_line("click 10 20")).name == "Send"
    await ex.execute(parse_line("scroll 0 0 down 2"), ctx)
    assert inp.log[-2:] == [("move", 1920, 0), ("scroll", "down", 2)]
    await ex.execute(parse_line("drag 0 0 10 10"), ctx)
    assert inp.log[-1] == ("drag", 1920, 0, 1940, 20)
    await ex.execute(parse_line("key ctrl+a delete"), ctx)
    assert inp.log[-2:] == [("key", "ctrl+a"), ("key", "delete")]
    bad = await ex.execute(parse_line("key ctrl+nope"), ctx)
    assert not bad.ok and "unknown key" in bad.output


async def test_desktop_executor_falls_back_to_element_rect(ctx, registry, monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "incanta.perception.elements", None)  # not installed
    el = SimpleNamespace(role="entry", name="To", rect=(100, 200, 50, 20))
    table = SimpleNamespace(get=lambda i: el if i == 4 else None)
    inp = FakeInput()
    ex = DesktopExecutor(None, table, registry, inp)
    res = await ex.execute(parse_line('type #4 "bob"', table), ctx)
    assert res.ok and inp.log == [("click", 125, 210, "left", 1), ("type", "bob")]


async def test_desktop_executor_uses_elements_act(ctx, registry, monkeypatch):
    import sys

    calls = []

    async def act(ctx, el_id, action, text=None):
        calls.append((el_id, action, text))
        return SimpleNamespace(ok=el_id == 1, reason="" if el_id == 1 else "stale_target")

    monkeypatch.setitem(sys.modules, "incanta.perception.elements", SimpleNamespace(act=act))
    ex = DesktopExecutor(None, {1, 2}, registry, FakeInput())
    assert (await ex.execute(parse_line("press #1", {1, 2}), ctx)).ok
    stale = await ex.execute(parse_line("press #2", {1, 2}), ctx)
    assert not stale.ok and "stale_target" in stale.output
    assert calls == [(1, "press", None), (2, "press", None)]


async def test_call_and_open_go_through_the_registry(ctx, registry):
    res = await call_tool(registry, parse_line("call set_volume 30"), ctx)
    assert res.ok and res.output == "Volume set to 30%."
    res = await call_tool(registry, parse_line('call set_volume {"percent": "45"}'), ctx)
    assert res.output == "Volume set to 45%."
    res = await call_tool(registry, parse_line("call open_app visual studio code"), ctx)
    assert res.output == "Opened visual studio code."
    res = await call_tool(registry, parse_line("call fly_away"), ctx)
    assert not res.ok
    res = await call_tool(registry, parse_line("call set_volume loud"), ctx)
    assert not res.ok and "bad arguments" in res.output
    ex = DesktopExecutor(None, None, registry, FakeInput())
    res = await ex.execute(parse_line('open "firefox"'), ctx)
    assert res.ok and res.output == "Opened firefox."


def _press_setup(monkeypatch, setting, role="push button", rect=(100, 200, 40, 20), stale=False):
    import sys

    from incanta.brain import dispatch

    calls = []

    async def act(ctx, el_id, action, text=None):
        calls.append((el_id, action))
        return SimpleNamespace(ok=not stale, reason="stale_target" if stale else "")

    monkeypatch.setitem(sys.modules, "incanta.perception.elements", SimpleNamespace(act=act))
    monkeypatch.setattr(dispatch, "_cfg", lambda key, default: setting)
    el = SimpleNamespace(role=role, name="Documents", rect=rect)
    table = SimpleNamespace(get=lambda i: el if i == 3 else None)
    return calls, table


async def test_press_clicks_the_real_pointer_in_drive_mode(ctx, registry, monkeypatch):
    calls, table = _press_setup(monkeypatch, "auto")
    ctx.state["act_mode"] = "drive"
    inp = FakeInput()
    res = await DesktopExecutor(None, table, registry, inp).execute(parse_line("press #3", table), ctx)
    assert res.ok and inp.log == [("click", 120, 210, "left", 1)] and calls == [(3, "check")]


async def test_press_does_not_click_a_target_that_changed(ctx, registry, monkeypatch):
    _, table = _press_setup(monkeypatch, "auto", stale=True)
    ctx.state["act_mode"] = "drive"
    inp = FakeInput()
    res = await DesktopExecutor(None, table, registry, inp).execute(parse_line("press #3", table), ctx)
    assert not res.ok and "stale_target" in res.output and inp.log == []


async def test_press_double_clicks_items_that_open(ctx, registry, monkeypatch):
    _, table = _press_setup(monkeypatch, "auto", role="list item")
    ctx.state["act_mode"] = "drive"
    inp = FakeInput()
    await DesktopExecutor(None, table, registry, inp).execute(parse_line("press #3", table), ctx)
    assert inp.log == [("click", 120, 210, "left", 2)]


async def test_press_stays_in_the_background_when_auto_and_not_driving(ctx, registry, monkeypatch):
    calls, table = _press_setup(monkeypatch, "auto")
    ctx.state["act_mode"] = "background"
    inp = FakeInput()
    await DesktopExecutor(None, table, registry, inp).execute(parse_line("press #3", table), ctx)
    assert inp.log == [] and calls == [(3, "press")]


async def test_press_never_moves_the_pointer_when_set_to_never(ctx, registry, monkeypatch):
    calls, table = _press_setup(monkeypatch, "never")
    ctx.state["act_mode"] = "drive"
    inp = FakeInput()
    await DesktopExecutor(None, table, registry, inp).execute(parse_line("press #3", table), ctx)
    assert inp.log == [] and calls == [(3, "press")]


async def test_press_falls_back_when_the_element_is_off_screen(ctx, registry, monkeypatch):
    calls, table = _press_setup(monkeypatch, "auto", rect=(5000, 10, 40, 20))
    ctx.state["act_mode"] = "drive"
    frame = SimpleNamespace(scale=1.0, origin=(0, 0), width=1920, height=1080)
    inp = FakeInput()
    await DesktopExecutor(frame, table, registry, inp).execute(parse_line("press #3", table), ctx)
    assert inp.log == [] and calls == [(3, "press")]


async def test_press_always_still_respects_the_mode_check(ctx, registry, monkeypatch):
    calls, table = _press_setup(monkeypatch, "always")
    ctx.state["act_mode"] = "guide"
    inp = FakeInput()
    await DesktopExecutor(None, table, registry, inp).execute(parse_line("press #3", table), ctx)
    assert inp.log == [] and calls == [(3, "press")]


async def test_typed_text_for_a_password_field_is_not_logged(ctx):
    seen = events(ctx)
    pw = SimpleNamespace(role="password text", name="Password", rect=(0, 0, 9, 9))
    table = SimpleNamespace(get=lambda i: pw if i == 2 else None)
    d = Dispatcher(ctx, FakeExecutor(), gate=None)
    d.submit(parse_line('type #2 "hunter2"', table))
    await d.finish()
    lines = [e.data["line"] for e in seen if e.kind == "line_dispatched"]
    assert lines == ['type #2 "***"']
