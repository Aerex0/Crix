import asyncio
from typing import Literal

import pytest

from incanta.config import Config
from incanta.core.confirm import ConfirmBroker, parse_yes_no
from incanta.core.context import ToolContext
from incanta.core.events import EventBus
from incanta.core.tools import Risk, ToolRegistry, ToolResult, tool


@pytest.fixture
def reg():
    return ToolRegistry()


def make_ctx(answer: bool | None = True, mode="normal", **kw):
    asked: list[str] = []

    async def confirm(prompt, risk):
        asked.append(prompt)
        return bool(answer)

    ctx = ToolContext(confirm_fn=confirm, mode=mode, bus=EventBus(), audit_path=None, **kw)
    ctx.asked = asked  # type: ignore[attr-defined]
    return ctx


def test_schema_from_signature(reg):
    @tool(registry=reg)
    def f(ctx: ToolContext, name: str, mode: Literal["a", "b"] = "a", n: int | None = None, tags: list[str] | None = None):
        """Do f.

        Args:
            name: The name.
            mode: Which mode.
        """

    spec = reg.get("f")
    assert spec.wants_ctx
    p = spec.parameters
    assert p["required"] == ["name"]
    assert p["properties"]["mode"]["enum"] == ["a", "b"]
    assert p["properties"]["mode"]["default"] == "a"
    assert p["properties"]["n"]["type"] == "integer"
    assert p["properties"]["tags"]["type"] == "array"
    assert spec.description == "Do f."
    assert p["properties"]["name"]["description"] == "The name."


async def test_call_sync_and_async(reg):
    @tool(registry=reg)
    def s(x: int) -> str:
        """S."""
        return f"s{x}"

    @tool(registry=reg)
    async def a(x: int) -> ToolResult:
        """A."""
        return ToolResult(output=f"a{x}")

    ctx = make_ctx()
    assert (await reg.call("s", {"x": 1}, ctx)).output == "s1"
    assert (await reg.call("a", {"x": 2}, ctx)).output == "a2"


async def test_errors_are_results(reg):
    @tool(registry=reg)
    def boom():
        """Boom."""
        raise RuntimeError("bad")

    ctx = make_ctx()
    r = await reg.call("boom", {}, ctx)
    assert not r.ok and "bad" in r.output
    r = await reg.call("boom", {"unexpected": 1}, ctx)
    assert not r.ok and "Bad arguments" in r.output
    r = await reg.call("nope", {}, ctx)
    assert not r.ok


@pytest.mark.parametrize(
    "mode,risk,asks",
    [
        ("normal", Risk.LOW, False),
        ("normal", Risk.MEDIUM, True),
        ("careful", Risk.LOW, True),
        ("trusted", Risk.MEDIUM, False),
        ("trusted", Risk.HIGH, True),
    ],
)
async def test_confirm_thresholds(reg, mode, risk, asks):
    @tool(registry=reg, risk=risk, confirm="do {thing}")
    def act(thing: str):
        """Act."""
        return "done"

    ctx = make_ctx(answer=True, mode=mode)
    r = await reg.call("act", {"thing": "X"}, ctx)
    assert r.ok
    assert (ctx.asked == ["do X"]) is asks


async def test_denied(reg):
    @tool(registry=reg, risk=Risk.HIGH)
    def nuke():
        """Nuke."""
        raise AssertionError("must not run")

    ctx = make_ctx(answer=False)
    r = await reg.call("nuke", {}, ctx)
    assert not r.ok and r.output.startswith("Cancelled")


async def test_dry_run(reg):
    @tool(registry=reg, risk=Risk.LOW)
    def click():
        """Click."""
        raise AssertionError("must not run")

    ctx = make_ctx(dry_run=True)
    r = await reg.call("click", {}, ctx)
    assert r.ok and "dry-run" in r.output


async def test_broker():
    b = ConfirmBroker()
    t = asyncio.create_task(b.wait("ok?", 2, timeout=1))
    await asyncio.sleep(0)
    assert b.pending == "ok?"
    assert b.answer(True)
    assert await t is True
    assert await b.wait("again?", 2, timeout=0.05) is False


@pytest.mark.parametrize(
    "text,expected",
    [("yes please", True), ("yeah go ahead", True), ("no", False), ("don't do that", False), ("hmm", None), ("okay", True),
     ("y", True), ("n", False), (" Y. ", True), ("y no", False), ("yo", None)],
)
def test_yes_no(text, expected):
    assert parse_yes_no(text) is expected


def test_config_dotted():
    c = Config({"llm": {"model": "sarvam-105b", "vision": {"model": "x"}}})
    assert c.get("llm.model") == "sarvam-105b"
    assert c.get("llm.vision.model") == "x"
    assert c.get("llm.missing", 5) == 5
    c.set("a.b", 1)
    assert c.get("a.b") == 1
