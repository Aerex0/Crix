import re

import pytest
import yaml

from incanta.core.tools import REGISTRY, Risk, tool
from incanta.skills.loader import SkillLibrary, bundled_dir, parse_skill

KNOWN_TOOLS = {
    "set_volume", "media_control", "open_app", "focus_window", "look_at_screen", "run_command", "web_search",
    "do_not_disturb", "list_windows", "close_window", "find_files", "move_file", "system_health", "get_time", "get_date",
    "list_reminders", "recall", "remember", "set_timer", "set_reminder", "fetch_page", "open_url", "set_brightness",
}

SKILL = """---
name: test-skill
description: A test.
triggers: ["do the thing", "Thing Time"]
tools: [open_app]
args:
  app: {description: "App", default: "firefox"}
  who: {description: "Person", required: true}
---
1. open_app("{{app}}") for {{who}}.
"""


def test_parse_frontmatter():
    s = parse_skill(SKILL)
    assert s.name == "test-skill" and s.triggers == ["do the thing", "thing time"]
    assert s.tools == ["open_app"]
    assert s.render({"who": "me"}) == '1. open_app("firefox") for me.'
    with pytest.raises(ValueError):
        s.render({})
    with pytest.raises(ValueError):
        parse_skill("no frontmatter here")


def test_library_match_and_snippet(tmp_path):
    d = tmp_path / "s"
    d.mkdir()
    (d / "t.md").write_text(SKILL)
    (d / "broken.md").write_text("---\n: [\n---\nbody")
    lib = SkillLibrary([(d, False)])
    assert "test-skill" in lib.skills and len(lib.errors) == 1
    assert lib.match("hey incanta, do the thing please").name == "test-skill"
    assert lib.match("something else") is None
    assert "test-skill: A test." in lib.prompt_snippet()
    text = lib.instructions("test skill", {"who": "Bob"})
    assert "Use only these tools" in text and "for Bob" in text


def test_bundled_examples_are_valid():
    d = bundled_dir()
    assert d is not None
    lib = SkillLibrary([(d, True)])
    assert not lib.errors, lib.errors
    assert len(lib.skills) >= 6
    for s in lib.skills.values():
        assert s.description and s.triggers and s.body
        assert set(s.tools) <= KNOWN_TOOLS, (s.name, set(s.tools) - KNOWN_TOOLS)


def test_bundled_examples_use_real_tools():
    """Every snake_case tool a bundled skill mentions must exist in the real registry."""
    import incanta.tools

    incanta.tools.load_all()
    real = {t.name for t in REGISTRY.all()}
    params = {p for t in REGISTRY.all() for p in t.parameters.get("properties", {})}
    lib = SkillLibrary([(bundled_dir(), True)])
    for s in lib.skills.values():
        mentioned = set(s.tools) | (set(re.findall(r"\b([a-z]+(?:_[a-z]+)+)\b", s.body)) - params - set(s.args))
        assert mentioned <= real, (s.name, sorted(mentioned - real))


async def test_run_skill_tool(ctx):
    import incanta.tools.skills  # noqa: F401

    res = await REGISTRY.call("run_skill", {"name": "focus-mode", "args": {"minutes": 25}}, ctx)
    assert res.ok and "25 minutes" in res.output and "Execute this plan" in res.output


# ---------------------------------------------------------------------------
# Macros
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_tools():
    calls = []

    @tool(name="zz_vol", risk=Risk.LOW, category="zztest")
    def vol(percent: int) -> str:
        """Volume."""
        calls.append(("vol", percent))
        return "ok"

    @tool(name="zz_write", risk=Risk.MEDIUM, category="zztest")
    def write(text: str) -> str:
        """Write."""
        calls.append(("write", text))
        return "written"

    @tool(name="zz_fail", category="zztest")
    def fail() -> str:
        """Fail."""
        raise RuntimeError("nope")

    yield calls
    for n in ("zz_vol", "zz_write", "zz_fail"):
        REGISTRY.unregister(n)


async def test_macro_record_and_replay(fake_tools, ctx):
    import incanta.tools.skills  # noqa: F401
    from incanta.skills import macros

    await REGISTRY.call("start_recording", {"name": "Morning Setup"}, ctx)
    await REGISTRY.call("zz_vol", {"percent": 30}, ctx)
    await REGISTRY.call("zz_fail", {}, ctx)            # failed: not recorded
    await REGISTRY.call("recall", {"query": "x"}, ctx)   # skipped tool (may be unknown)
    await REGISTRY.call("zz_write", {"text": "hi"}, ctx)
    res = await REGISTRY.call("stop_recording", {}, ctx)
    assert "2 steps" in res.output

    saved = yaml.safe_load((macros.macros_dir() / "morning-setup.yaml").read_text())
    assert [s["tool"] for s in saved["steps"]] == ["zz_vol", "zz_write"]

    fake_tools.clear()
    ctx.asked.clear()
    res = await REGISTRY.call("play_macro", {"name": "morning setup", "speed": 0}, ctx)
    assert res.ok, res.output
    assert fake_tools == [("vol", 30), ("write", "hi")]
    assert len(ctx.asked) == 1 and "zz_write" in ctx.asked[0]  # confirmed once, at max risk


async def test_macro_replay_declined(fake_tools):
    from incanta.core.context import ToolContext
    from incanta.skills import macros

    macros.save_macro(macros.Macro("m", [macros.Step("zz_write", {"text": "x"})]))

    async def no(p, r):
        return False

    res = await REGISTRY.call("play_macro", {"name": "m"}, ToolContext(confirm_fn=no))
    assert not res.ok and "Cancelled" in res.output and fake_tools == []


def test_skills_cli(capsys):
    from incanta.skills.cli import main

    assert main(["skills", "list"]) == 0
    assert "focus-mode" in capsys.readouterr().out
    assert main(["routines", "test", "every", "weekday", "at", "9"]) == 0
    assert "weekdays at 09:00" in capsys.readouterr().out
    assert main(["skills", "new", "my-thing"]) == 0
    from incanta.skills.loader import user_dir

    assert (user_dir() / "my-thing.md").exists()
