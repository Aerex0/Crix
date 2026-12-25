"""Screen mode end to end: fake streaming model, fake frames, fake table, fake executor."""

import asyncio
import io
import time
from types import SimpleNamespace

import pytest

from brain_fakes import call_chunks, text_chunks
from incanta.brain.agent import IncantaAgent, use_screen
from incanta.brain.dispatch import LineResult
from incanta.brain.observe import Observation, crop_zoom
from incanta.brain.prompt import build_screen_prompt


class StreamLLM:
    """Streams scripted replies as text deltas, ``delay`` seconds apart."""

    def __init__(self, replies, delay=0.02, size=4):
        self.replies = list(replies)
        self.delay = delay
        self.size = size
        self.seen = []
        self.provider, self.model = "fake", "fake-model"
        self.finished_at = []

    async def stream_text(self, messages, *, stats=None, **kw):
        self.seen.append(messages)
        text = self.replies.pop(0) if self.replies else 'done "ok"'
        stats.started = time.monotonic()
        for i in range(0, len(text), self.size):
            await asyncio.sleep(self.delay)
            if stats.first_token_at is None:
                stats.first_token_at = time.monotonic()
            stats.chars += len(text[i:i + self.size])
            yield text[i:i + self.size]
        self.finished_at.append(time.monotonic())

    async def stream(self, messages, tools=None, **kw):
        raise AssertionError("screen mode streams text")
        yield  # pragma: no cover


class Table:
    window_title, app = "Inbox", "mail"

    def __init__(self, ids=(3, 7)):
        self.els = {i: SimpleNamespace(id=i, role="button", name=f"B{i}", rect=(0, 0, 10, 10)) for i in ids}

    def get(self, i):
        return self.els.get(i)

    def at(self, x, y):
        return None

    def render(self, max_items=80):
        return "\n".join(f'#{i} button "B{i}"' for i in self.els)


class Exec:
    def __init__(self, log, fail_on=()):
        self.log, self.fail_on = log, set(fail_on)

    def target(self, cmd):
        return cmd.args.get("element")

    async def execute(self, cmd, ctx):
        self.log.append((time.monotonic(), cmd.raw))
        ok = cmd.raw not in self.fail_on
        if ok:
            ctx.emit("input_posted", t=time.monotonic(), backend="fake")  # what the input guard does
        return LineResult(ok, "" if ok else "nope")


def make_agent(ctx, registry, llm, fail_on=(), table=True, frame=True):
    log = []
    agent = IncantaAgent(ctx, registry, llm, use_router=False)
    agent.screen_mode = "always"
    frames = []

    async def observe(ctx, zoom=None):
        f = SimpleNamespace(jpeg=b"\xff\xd8\xff fake", width=1280, height=720, scale=1.0, origin=(0, 0), t=0, seq=len(frames))
        frames.append(zoom)
        return Observation(f if frame else None, Table() if table else None, b"\xff\xd8\xffzoom" if zoom else None)

    agent.observe = observe
    agent.executor_factory = lambda frame, table: Exec(log, fail_on)
    return agent, log, frames


async def collect(agent, text):
    return [c async for c in agent.run_turn(text)]


@pytest.fixture(autouse=True)
def _fast_settle(monkeypatch):
    import incanta.brain.observe as observe

    async def settle(ctx, since, timeout=2.0):
        return True, 5, "fake"

    monkeypatch.setattr(observe, "settle", settle)


async def test_first_action_runs_before_the_stream_ends(registry, ctx):
    llm = StreamLLM(['press #3\ntype "hello there friend"\nkey enter\ndone "Sent it"'], delay=0.02)
    agent, log, _ = make_agent(ctx, registry, llm)
    seen = []
    ctx.bus.subscribe(lambda e: seen.append(e), None)
    out = await collect(agent, "send hello in the mail app")
    assert out == ["Sent it"]
    assert [raw for _, raw in log] == ["press #3", 'type "hello there friend"', "key enter"]
    assert log[0][0] < llm.finished_at[0], "first line should run while the model is still writing"
    kinds = [e.kind for e in seen]
    assert kinds.index("llm_first_token") < kinds.index("line_dispatched") < kinds.index("input_posted")
    ttft = next(e for e in seen if e.kind == "llm_first_token").data
    assert ttft["ttft_ms"] is not None and ttft["turn_id"]
    assert agent.history[-1] == {"role": "assistant", "content": "Sent it"}


async def test_failed_line_stops_turn_and_is_reported_next_step(registry, ctx):
    llm = StreamLLM(["click 10 10\nkey ctrl+l\nkey enter\n", 'press #7\ndone "fixed"'])
    agent, log, _ = make_agent(ctx, registry, llm, fail_on={"key ctrl+l"})
    out = await collect(agent, "do it")
    assert out == ["fixed"]
    assert [raw for _, raw in log] == ["click 10 10", "key ctrl+l", "press #7"]
    second = llm.seen[1]
    user = second[-1]["content"][0]["text"] if isinstance(second[-1]["content"], list) else second[-1]["content"]
    assert "FAILED: key ctrl+l -> nope" in user
    # previous lines are in the short step history
    assert any(m["role"] == "assistant" and "key ctrl+l" in m["content"] for m in second)


async def test_unknown_element_is_rejected_not_run(registry, ctx):
    llm = StreamLLM(["press #99\nkey enter\n", 'done "ok"'])
    agent, log, _ = make_agent(ctx, registry, llm)
    await collect(agent, "x")
    assert log == []
    assert "#99 is not in the element table" in str(llm.seen[1][-1]["content"])


async def test_call_lines_mix_tools_and_ui(registry, ctx):
    llm = StreamLLM(['call set_volume percent=20\nopen "spotify"\ndone "ok"'])
    agent, log, _ = make_agent(ctx, registry, llm)
    agent.executor_factory = None  # real executor: call and open go through the registry
    seen = []
    ctx.bus.subscribe(lambda e: seen.append(e), {"tool_result"})
    await collect(agent, "x")
    outs = [e.data["output"] for e in seen]
    assert outs == ["Volume set to 20%.", "Opened spotify."]


async def test_inspect_requests_a_zoom_next_step(registry, ctx, monkeypatch):
    import incanta.brain.models as models

    monkeypatch.setattr(models, "supports_vision", lambda p, m: True)
    llm = StreamLLM(["inspect 10 10 200 100\n", 'done "ok"'])
    agent, _, frames = make_agent(ctx, registry, llm)
    await collect(agent, "x")
    assert frames == [None, (10, 10, 200, 100)]
    parts = llm.seen[1][-1]["content"]
    assert [p["type"] for p in parts] == ["text", "image_url", "image_url"]


async def test_text_only_model_gets_the_table_and_no_image(registry, ctx, monkeypatch):
    import incanta.brain.models as models

    monkeypatch.setattr(models, "supports_vision", lambda p, m: False)
    llm = StreamLLM(['done "ok"'])
    agent, _, _ = make_agent(ctx, registry, llm)
    await collect(agent, "x")
    system, user = llm.seen[0][0]["content"], llm.seen[0][-1]["content"]
    assert isinstance(user, str) and '#3 button "B3"' in user and "Window: Inbox (mail)" in user
    assert "no screenshot" in system


async def test_prose_reply_is_spoken_and_ends(registry, ctx):
    llm = StreamLLM(["I can't find a send button here."])
    agent, log, _ = make_agent(ctx, registry, llm)
    assert await collect(agent, "x") == ["I can't find a send button here."]


async def test_step_cap(registry, ctx):
    llm = StreamLLM(["scroll down\n"] * 5)
    agent, log, _ = make_agent(ctx, registry, llm)
    agent.screen_max_steps = 3
    out = await collect(agent, "x")
    assert len(log) == 3 and "stopped after 3 screen steps" in out[-1]


async def test_json_mode_can_switch_to_screen_mode(registry, ctx):
    class Mixed(StreamLLM):
        def __init__(self):
            super().__init__(['key ctrl+s\ndone "Saved"'])
            self.chunks = [call_chunks("use_screen", {"task": "save the document"}), text_chunks("Saved it.")]

        async def stream(self, messages, tools=None, **kw):
            self.tools = tools
            for c in self.chunks.pop(0):
                yield c

    llm = Mixed()
    agent, log, _ = make_agent(ctx, registry, llm)
    agent.screen_mode = "auto"
    out = await collect(agent, "save what I am typing")
    assert [raw for _, raw in log] == ["key ctrl+s"]
    assert out == ["Saved it."]
    assert any(t["function"]["name"] == "use_screen" for t in llm.tools)
    assert any(m["role"] == "tool" and m["content"] == "Saved" for m in agent.history)


async def test_use_screen_is_only_offered_for_ui_requests(registry, ctx):
    class Plain(StreamLLM):
        async def stream(self, messages, tools=None, **kw):
            self.tools = tools
            for c in text_chunks("It is noon."):
                yield c

    llm = Plain([])
    agent, _, _ = make_agent(ctx, registry, llm)
    agent.screen_mode = "auto"
    await collect(agent, "what time is it")
    assert not any(t["function"]["name"] == "use_screen" for t in llm.tools or [])


@pytest.mark.parametrize("task, want", [
    ("click the blue button", True),
    ("fill in the form with my address", True),
    ("reply to the last message in this window", True),
    ("scroll down a bit", True),
    ("what's on screen", False),
    ("set the volume to 30", False),
    ("open firefox", False),
    ("what time is it", False),
])
def test_use_screen_heuristic(task, want):
    assert use_screen(task) is want


def test_screen_prompt_is_small():
    text = build_screen_prompt(image=True, table=True)
    assert len(text) < 2200  # about 500 tokens; it is sent on every step
    assert "press #N" in text and 'done "' in text


def test_crop_zoom_enlarges_region():
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (400, 300), "white").save(buf, format="JPEG")
    out = crop_zoom(buf.getvalue(), (10, 10, 100, 50))
    img = Image.open(io.BytesIO(out))
    assert img.size == (400, 200)  # 4x cap


# -- app maps: replay first, remember what worked ---------------------------------


async def test_finished_screen_task_is_saved_as_an_app_path(registry, ctx):
    from incanta.skills import appmaps

    llm = StreamLLM(['press #3\ntype "cats"\nkey enter\ndone "Searched"'], delay=0)
    agent, log, _ = make_agent(ctx, registry, llm)
    await collect(agent, "search for cats")
    entries = appmaps.load_map("mail").entries
    assert len(entries) == 1
    assert [s.action for s in entries[0].steps] == ["press", "type", "keys"]


async def test_a_saved_path_replays_without_the_model(registry, ctx, monkeypatch):
    from types import SimpleNamespace as NS

    from incanta.skills import appmaps

    calls = []

    async def fake_replay(ctx, text, app=None, **kw):
        calls.append(text)
        return NS(ok=True, summary=lambda: "ok")

    monkeypatch.setattr(appmaps, "try_replay", fake_replay)
    llm = StreamLLM([])
    agent, log, _ = make_agent(ctx, registry, llm)
    out = await collect(agent, "search for owls")
    assert calls == ["search for owls"] and out == ["Done."] and llm.seen == []


async def test_a_broken_replay_hands_over_and_the_path_heals(registry, ctx, monkeypatch):
    from types import SimpleNamespace as NS

    from incanta.skills import appmaps

    healed = []
    plan = NS(app="mail")
    broken = NS(ok=False, plan=plan, executed=[], summary=lambda: "stopped",
                handoff=lambda: "A saved path was replayed. Stopped at step 1: not_found.")

    async def fake_replay(ctx, text, app=None, **kw):
        return broken

    monkeypatch.setattr(appmaps, "try_replay", fake_replay)
    monkeypatch.setattr(appmaps, "record_success", lambda task, app, steps, **kw: healed.append(kw.get("heal")))
    llm = StreamLLM(['press #7\ndone "Fixed"'], delay=0)
    agent, log, _ = make_agent(ctx, registry, llm)
    out = await collect(agent, "search for owls")
    assert out == ["Fixed"]
    first_prompt = llm.seen[0][-1]["content"]
    text = first_prompt if isinstance(first_prompt, str) else first_prompt[0]["text"]
    assert "Stopped at step 1" in text
    assert healed == [plan]


def _last_user_text(llm, call):
    content = llm.seen[call][-1]["content"]
    return content[0]["text"] if isinstance(content, list) else content


async def test_done_is_sent_back_when_the_screen_did_not_change(registry, ctx, monkeypatch):
    from incanta.brain import observe

    async def settle(ctx, since, timeout=2.0):
        return False, 1500, "timeout"

    monkeypatch.setattr(observe, "settle", settle)
    llm = StreamLLM(['press #3\ndone "Opened it"', 'done "Could not open it"'])
    agent, log, _ = make_agent(ctx, registry, llm)
    out = await collect(agent, "open it")
    assert out == ["Could not open it"]
    assert "screen did not change" in _last_user_text(llm, 1)


async def test_done_claiming_a_path_not_on_screen_is_sent_back(registry, ctx):
    llm = StreamLLM(['press #3\ndone "Now in ~/Documents/projects/Notes"', 'done "Inbox is open"'])
    agent, log, _ = make_agent(ctx, registry, llm)
    out = await collect(agent, "open notes")
    assert out == ["Inbox is open"]
    assert '"Notes" is not on screen' in _last_user_text(llm, 1)


async def test_a_done_that_keeps_failing_is_accepted_after_two_doubts(registry, ctx):
    claim = 'press #3\ndone "Now in /a/Nowhere"'
    llm = StreamLLM([claim, claim, claim])
    agent, log, _ = make_agent(ctx, registry, llm)
    out = await collect(agent, "go")
    assert out == ["Now in /a/Nowhere"] and len(llm.seen) == 3


def test_screen_mode_uses_the_main_model_unless_a_screen_model_is_configured(registry, ctx, monkeypatch):
    from incanta.brain import agent as agent_module
    from incanta.brain import llm as llm_module

    main = object()
    screen = object()
    monkeypatch.setattr(llm_module, "get_llm", lambda role="main": screen if role == "screen" else main)
    sections: dict = {}
    monkeypatch.setattr(agent_module, "get_config", lambda: SimpleNamespace(section=lambda name: sections.get(name, {}), get=lambda k, d=None: d))
    assert IncantaAgent(ctx, registry, llm=main).screen_llm is main
    sections["llm.screen"] = {"model": "glm5.3-flash"}
    assert IncantaAgent(ctx, registry, llm=main).screen_llm is screen


def test_a_named_or_focused_app_goes_to_screen_mode(registry, ctx):
    from incanta.brain.appscope import AppScope

    agent = IncantaAgent(ctx, registry, llm=object())
    agent.screen_mode = "auto"
    scope = AppScope("thunar", "aerex - Thunar", "named")
    assert agent._wants_screen("in thunar, open documents", [], scope)
    assert not agent._wants_screen("open documents", [], None)
    assert not agent._wants_screen("in thunar, open documents", [b"img"], scope)


async def test_a_named_app_is_focused_before_looking(registry, ctx, monkeypatch):
    from incanta.brain.appscope import AppScope
    from incanta.core.tools import ToolResult

    calls = []

    async def call(name, args, c):
        calls.append((name, args))
        return ToolResult(ok=True, output="")

    agent = IncantaAgent(ctx, registry, llm=object())
    monkeypatch.setattr(agent.registry, "call", call)
    await agent._focus_scope(AppScope("thunar", "aerex - Thunar", "named"))
    await agent._focus_scope(AppScope("thunar", "aerex - Thunar", "focused"))
    assert calls == [("focus_window", {"query": "thunar"})]
