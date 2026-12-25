import asyncio
from types import SimpleNamespace

from incanta import cli


class FakeAgent:
    def __init__(self):
        self.ctx = SimpleNamespace(state={})
        self.seen: list[str] = []

    async def run_turn(self, text):
        self.seen.append(self.ctx.state["turn_id"])
        yield "ok"


def test_each_typed_request_gets_its_own_turn_id():
    agent = FakeAgent()
    console = SimpleNamespace(print=lambda *a, **k: None)
    asyncio.run(cli._print_turn(console, agent, "first"))
    asyncio.run(cli._print_turn(console, agent, "second"))
    assert all(agent.seen) and agent.seen[0] != agent.seen[1]
