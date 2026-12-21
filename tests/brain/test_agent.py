import asyncio
import json

import pytest

from brain_fakes import FakeLLM, call_chunks, text_chunks
from incanta.brain.agent import IncantaAgent, SentenceSplitter, clean_for_speech, extract_text_tool_calls, parse_arguments


async def collect(agent, text, **kw):
    return [c async for c in agent.run_turn(text, **kw)]


async def test_tool_loop_streams_sentences(registry, ctx):
    llm = FakeLLM([
        text_chunks("Checking that now. ") + call_chunks("get_time", {}, 0) + call_chunks("calculate", {"expression": "17*23"}, 1),
        text_chunks("It is 9:41 AM. And 17 times 23 is 391."),
    ])
    agent = IncantaAgent(ctx, registry, llm, use_router=False)
    chunks = await collect(agent, "what time is it and what is 17*23")
    assert chunks == ["Checking that now.", "It is 9:41 AM.", "And 17 times 23 is 391."]
    tool_msgs = [m for m in agent.history if m["role"] == "tool"]
    assert [m["content"] for m in tool_msgs] == ["It's 9:41 AM.", "17*23 = 391"]
    # second model call saw the tool results
    assert any(m.get("role") == "tool" for m in llm.seen[1])


async def test_malformed_args_are_repaired_or_reported(registry, ctx):
    llm = FakeLLM([
        call_chunks("set_volume", "{'percent': '40',}", 0),          # python-ish, string number: repaired
        call_chunks("set_volume", '{"level": 3}', 0, "c2"),           # missing required: error sent back
        call_chunks("set_volume", '{"percent": 55}', 0, "c3"),
        text_chunks("Volume is 55 percent."),
    ])
    agent = IncantaAgent(ctx, registry, llm, use_router=False)
    await collect(agent, "set the volume")
    tools = [m["content"] for m in agent.history if m["role"] == "tool"]
    assert tools[0] == "Volume set to 40%."
    assert tools[1].startswith("Invalid arguments for set_volume: missing required 'percent'")
    assert tools[2] == "Volume set to 55%."
    # history stores valid JSON args only
    for m in agent.history:
        for tc in m.get("tool_calls") or []:
            json.loads(tc["function"]["arguments"])


async def test_text_tool_call_fallback(registry, ctx):
    llm = FakeLLM([
        text_chunks('<tool_call>{"name": "get_time", "arguments": {}}</tool_call>'),
        text_chunks("It's 9:41."),
    ])
    agent = IncantaAgent(ctx, registry, llm, use_router=False)
    chunks = await collect(agent, "time?")
    assert chunks == ["It's 9:41."]
    assert any(m["role"] == "tool" and "9:41" in m["content"] for m in agent.history)


async def test_unknown_tool(registry, ctx):
    llm = FakeLLM([call_chunks("fly_to_moon", {}), text_chunks("I can't do that.")])
    agent = IncantaAgent(ctx, registry, llm, use_router=False)
    await collect(agent, "fly")
    assert "no tool named 'fly_to_moon'" in [m for m in agent.history if m["role"] == "tool"][0]["content"]


async def test_max_steps(registry, ctx, monkeypatch):
    llm = FakeLLM([call_chunks("get_time", {}, 0, f"c{i}") for i in range(10)])
    agent = IncantaAgent(ctx, registry, llm, use_router=False)
    agent.max_steps = 3
    chunks = await collect(agent, "loop forever")
    assert "stopped after 3 steps" in chunks[-1]


async def test_router_fast_path_skips_llm(registry, ctx):
    llm = FakeLLM([])
    agent = IncantaAgent(ctx, registry, llm)
    assert await collect(agent, "volume to fifty") == ["Volume set to 50%."]
    assert llm.seen == []
    assert agent.history[-1] == {"role": "assistant", "content": "Volume set to 50%."}


async def test_image_attached_for_vision_models(registry, ctx, monkeypatch):
    import incanta.brain.models as models

    monkeypatch.setattr(models, "supports_vision", lambda p, m: True)
    llm = FakeLLM([call_chunks("take_screenshot", {}), text_chunks("I see a desktop.")])
    agent = IncantaAgent(ctx, registry, llm, use_router=False)
    await collect(agent, "what's on screen")
    img_msgs = [m for m in llm.seen[1] if isinstance(m.get("content"), list)]
    assert img_msgs and img_msgs[0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")


async def test_screenshots_are_withheld_until_the_user_agrees(registry, ctx, monkeypatch):
    import incanta.brain.models as models
    from incanta.config import get_config

    monkeypatch.setattr(models, "supports_vision", lambda p, m: True)
    get_config().set("privacy.ask_consent", True)
    asked = []

    async def no(prompt, risk):
        asked.append(prompt)
        return False

    ctx.confirm_fn = no
    llm = FakeLLM([call_chunks("take_screenshot", {}), text_chunks("I can't see it.")])
    agent = IncantaAgent(ctx, registry, llm, use_router=False)
    await collect(agent, "what's on screen")
    assert asked and "screen" in asked[0].lower()
    sent = [m for m in llm.seen[1] if isinstance(m.get("content"), list)]
    assert sent and all(p.get("type") == "text" for m in sent for p in m["content"])
    assert "withheld" in sent[-1]["content"][0]["text"]


async def test_interrupt_cancels_and_keeps_history_valid(registry, ctx):
    llm = FakeLLM([text_chunks("This is a very long answer that keeps going. " * 50, size=3)], delay=0.01)
    agent = IncantaAgent(ctx, registry, llm, use_router=False)
    got = []

    async def consume():
        async for c in agent.run_turn("tell me a story"):
            got.append(c)

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.3)
    agent.interrupt()
    await asyncio.wait_for(task, 2)
    assert 0 < len(got) < 50
    assert not agent.busy
    assert agent.history[-1]["role"] == "assistant"


async def test_interrupt_mid_tool_adds_results(registry, ctx):
    from incanta.core.tools import tool

    @tool(registry=registry)
    async def slow() -> str:
        """Slow."""
        await asyncio.sleep(10)
        return "done"

    llm = FakeLLM([call_chunks("slow", {})])
    agent = IncantaAgent(ctx, registry, llm, use_router=False)
    task = asyncio.create_task(collect(agent, "do slow"))
    await asyncio.sleep(0.1)
    agent.interrupt()
    await asyncio.wait_for(task, 2)
    ids = {tc["id"] for m in agent.history for tc in m.get("tool_calls") or []}
    answered = {m["tool_call_id"] for m in agent.history if m["role"] == "tool"}
    assert ids == answered


async def test_reset(registry, ctx):
    agent = IncantaAgent(ctx, registry, FakeLLM([text_chunks("Hi there friend.")]), use_router=False)
    await collect(agent, "hi")
    assert agent.history
    agent.reset()
    assert agent.history == []


async def test_llm_failure_gives_spoken_error(registry, ctx):
    from incanta.brain.llm import AllModelsFailed

    class Broken(FakeLLM):
        async def stream(self, messages, tools=None, **kw):
            raise AllModelsFailed([("x:y", "RateLimitError: 429")])
            yield  # pragma: no cover

    agent = IncantaAgent(ctx, registry, Broken([]), use_router=False)
    chunks = await collect(agent, "hello")
    assert "rate limited" in chunks[0]


def test_trim_drops_old_turns(registry, ctx):
    agent = IncantaAgent(ctx, registry, FakeLLM([]), use_router=False)
    agent.history_tokens = 300
    for i in range(20):
        agent.history += [{"role": "user", "content": f"question {i} " + "x" * 200}, {"role": "assistant", "content": "ok"}]
    trimmed = agent._trimmed()
    assert trimmed[0]["role"] == "user" and len(trimmed) < 40
    assert trimmed[-2]["content"].startswith("question 19")


def test_parse_arguments_coercion(registry):
    spec = registry.get("media_control")
    assert parse_arguments('{"action": "pause"}', spec) == ({"action": "pause"}, None)
    args, err = parse_arguments('{"action": "dance"}', spec)
    assert args is None and "must be one of" in err
    assert parse_arguments('"{\\"action\\": \\"next\\"}"', spec)[0] == {"action": "next"}  # double-encoded
    assert parse_arguments("```json\n{\"action\": \"play\"}\n```", spec)[0] == {"action": "play"}
    assert parse_arguments("not json at all", spec)[0] is None


def test_extract_text_tool_calls(registry):
    calls, rest = extract_text_tool_calls('Sure. ```json\n{"name": "open_app", "arguments": {"name": "gimp"}}\n```', registry)
    assert calls[0].name == "open_app" and json.loads(calls[0].arguments) == {"name": "gimp"}
    assert rest == "Sure."
    assert extract_text_tool_calls('{"name": "nope"}', registry)[0] == []


def test_speech_cleanup_and_splitter():
    assert clean_for_speech("**Done!** Here's `ls`:\n- one\n- two") == "Done! Here's ls:\none\ntwo"
    s = SentenceSplitter()
    out = s.feed("<think>hmm</think>Hello there, friend. How are") + s.feed(" you today? Fine")
    assert out == ["Hello there, friend.", "How are you today?"]
    assert s.flush() == "Fine"


async def test_json_path_marks_the_first_token(registry, ctx):
    seen = []
    ctx.bus.subscribe(lambda e: seen.append(e), {"llm_first_token"})
    ctx.state["turn_id"] = "v3"
    llm = FakeLLM([text_chunks("Hello there.")])
    agent = IncantaAgent(ctx, registry, llm, use_router=False)
    await collect(agent, "hi")
    assert len(seen) == 1 and seen[0].data["turn_id"] == "v3" and "t" in seen[0].data
