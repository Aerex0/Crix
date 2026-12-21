from types import SimpleNamespace

import pytest

from incanta.brain.lines import MAX_WAIT_MS, Command, LineParser, Rejected, looks_like_url, normalize, parse_line, to_screen


class Table:
    def __init__(self, ids):
        self.els = {i: SimpleNamespace(id=i, role="button", name=f"B{i}") for i in ids}

    def get(self, i):
        return self.els.get(i)


@pytest.mark.parametrize("line, verb, args", [
    ("click 10 20", "click", {"x": 10, "y": 20, "button": "left", "count": 1}),
    ("click(10, 20)", "click", {"x": 10, "y": 20, "button": "left", "count": 1}),
    ("- 1. `click 10, 20`", "click", {"x": 10, "y": 20, "button": "left", "count": 1}),
    ("Step 2: click 10 20 right x2", "click", {"x": 10, "y": 20, "button": "right", "count": 2}),
    ("right_click 5 6", "click", {"x": 5, "y": 6, "button": "right", "count": 1}),
    ("double 5 6", "click", {"x": 5, "y": 6, "button": "left", "count": 2}),
    ("click 3 4 x9", "click", {"x": 3, "y": 4, "button": "left", "count": 3}),
    ("drag 1 2 3 4", "drag", {"x1": 1, "y1": 2, "x2": 3, "y2": 4}),
    ("drag 1 2 -> 3 4", "drag", {"x1": 1, "y1": 2, "x2": 3, "y2": 4}),
    ("scroll down", "scroll", {"direction": "down", "amount": 3}),
    ("scroll up 5", "scroll", {"direction": "up", "amount": 5}),
    ("scroll 100 200 down 2", "scroll", {"x": 100, "y": 200, "direction": "down", "amount": 2}),
    ("scroll 100 200 0 -300", "scroll", {"x": 100, "y": 200, "direction": "up", "amount": 3}),
    ("key ctrl+s", "key", {"combo": "ctrl+s"}),
    ("key ctrl + shift + t", "key", {"combo": "ctrl+shift+t"}),
    ("press enter", "key", {"combo": "enter"}),
    ("hotkey alt+tab", "key", {"combo": "alt+tab"}),
    ('type "hi\\nthere"', "type", {"text": "hi\nthere"}),
    ("type \u201csmart quotes\u201d", "type", {"text": "smart quotes"}),
    ("type hello world", "type", {"text": "hello world"}),
    ('type "unclosed', "type", {"text": "unclosed"}),
    ("wait 300", "wait", {"ms": 300}),
    ("wait 1.5s", "wait", {"ms": 1500}),
    ("wait 99999", "wait", {"ms": MAX_WAIT_MS}),
    ('open "firefox"', "open", {"target": "firefox", "url": False}),
    ("open github.com/x", "open", {"target": "github.com/x", "url": True}),
    ("inspect 10 10 200 100", "inspect", {"x": 10, "y": 10, "w": 200, "h": 100}),
    ('say "On it"', "say", {"text": "On it"}),
    ('done "Sent the email"', "done", {"text": "Sent the email"}),
    ("Done.", "done", {"text": ""}),
    ("done", "done", {"text": ""}),
])
def test_parses_commands(line, verb, args):
    cmd = parse_line(line)
    assert isinstance(cmd, Command), cmd
    assert cmd.verb == verb
    assert cmd.args == args


@pytest.mark.parametrize("line", [
    "", "   ", "```", "```text", "I will click the button now.", "Click the Send button.",
    "Type your name in the box", "Wait, the button is disabled.", "Here is the plan:", "<b>",
])
def test_prose_is_ignored(line):
    assert parse_line(line) is None


@pytest.mark.parametrize("line, reason", [
    ("click the send button", "X Y"),
    ("click -5 10", "off the screenshot"),
    ("scroll sideways", "direction"),
    ("wait soon", "milliseconds"),
    ("inspect 1 2 3 4", "at least 8"),
    ('type ""', "needs text"),
    ("focus 12", "#N"),
])
def test_bad_commands_are_rejected_with_a_reason(line, reason):
    out = parse_line(line)
    assert isinstance(out, Rejected)
    assert reason in out.reason


def test_bounds_reject_offscreen_coordinates():
    assert isinstance(parse_line("click 1300 10", bounds=(1280, 720)), Rejected)
    assert isinstance(parse_line("click 1279 719", bounds=(1280, 720)), Command)


def test_element_lines_need_the_id_in_the_table():
    table = Table([3, 4])
    cmd = parse_line("press #3", table)
    assert cmd.verb == "press" and cmd.args["id"] == 3 and cmd.args["element"].name == "B3"
    assert cmd.describe() == 'press #3 (button "B3")'
    assert isinstance(parse_line("press #9", table), Rejected)
    assert isinstance(parse_line("press #3"), Rejected)  # no table this turn
    typed = parse_line('type #4 "hello"', table)
    assert typed.args["id"] == 4 and typed.args["text"] == "hello"
    assert parse_line("focus #4", table).verb == "focus"
    # click #N is a press; a set of ids works as a table too
    assert parse_line("click #3", {3}).verb == "press"


def test_call_arguments():
    cmd = parse_line('call set_volume {"percent": 30}')
    assert cmd.args == {"tool": "set_volume", "args": {"percent": 30}, "positional": []}
    cmd = parse_line("call set_volume 30")
    assert cmd.args["positional"] == ["30"]
    cmd = parse_line('call open_app name="fire fox" new_window = true')
    assert cmd.args["args"] == {"name": "fire fox", "new_window": "true"}
    cmd = parse_line("call set_volume(30)")
    assert cmd.args["tool"] == "set_volume" and cmd.args["positional"] == ["30"]
    assert isinstance(parse_line("call {bad}"), Rejected)
    assert isinstance(parse_line("call nope 1", tools={"set_volume"}), Rejected)
    assert isinstance(parse_line("call set_volume {not json"), Rejected)


def test_normalize():
    assert normalize("  * 3) `key ctrl+s`;") == "key ctrl+s"
    assert normalize("```") == ""


def test_looks_like_url():
    assert looks_like_url("https://x.org") and looks_like_url("news.ycombinator.com")
    assert not looks_like_url("firefox") and not looks_like_url("visual studio code")


def test_stream_partial_lines_across_chunks():
    p = LineParser()
    assert p.feed("cli") == []
    assert p.feed("ck 10 ") == []
    out = p.feed("20\nkey ctr")
    assert [c.verb for c in out] == ["click"] and out[0].index == 1
    assert p.feed("l+s") == []
    out = p.feed("\r\nwait 100\n")
    assert [c.verb for c in out] == ["key", "wait"]
    assert [c.index for c in out] == [2, 3]
    assert p.feed('done "ok"') == []
    assert [c.verb for c in p.flush()] == ["done"]


def test_stream_skips_fences_prose_and_think():
    p = LineParser()
    text = "<think>I should click 1 1\nthen more</think>Sure, here goes:\n```\nclick 5 5\n```\nkey enter"
    out = []
    for i in range(0, len(text), 3):
        out += p.feed(text[i:i + 3])
    out += p.flush()
    assert [c.raw for c in out] == ["click 5 5", "key enter"]
    assert p.prose == ["Sure, here goes:"]


def test_to_screen_uses_scale_and_origin():
    frame = SimpleNamespace(scale=0.5, origin=(100, 50))
    assert to_screen(frame, 10, 20) == (120, 90)
    assert to_screen(None, 3.4, 4.6) == (3, 5)


def test_to_screen_defers_to_the_frame_mapping():
    class Frame:
        scale, origin = 9.0, (9, 9)  # ignored: the frame's own mapping wins

        def to_screen(self, px, py):
            return px * 2 + 1, py * 2 + 1

    assert to_screen(Frame(), 10, 20) == (21, 41)
