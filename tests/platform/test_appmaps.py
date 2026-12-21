import time

import pytest
import yaml
from appmap_fakes import Element, ElementTable, FakeElements, FakeGate, FakeSettle, search_table

from incanta.skills import appmaps
from incanta.skills.appmaps import (
    AppMap,
    ExecutedStep,
    Locator,
    MapEntry,
    MapStep,
    align,
    infer_slots,
    locate,
    match_plan,
    record_success,
    replay,
    template_from,
)


def search_steps(table, text="cute cats"):
    return [
        ExecutedStep("press", element=table.get(2), table=table),
        ExecutedStep("type", element=table.get(2), table=table, text=text),
        ExecutedStep("keys", keys="Return"),
    ]


async def no_keys(ctx, keys):
    no_keys.sent.append(keys)
    return True


no_keys.sent = []


@pytest.fixture(autouse=True)
def _reset_keys():
    no_keys.sent.clear()


# -- intents and slots --------------------------------------------------------


def test_align_extracts_slots_and_keeps_case():
    assert align("search for {query}", "hey incanta, search for Cute Cats please") == (1.0, {"query": "Cute Cats"})
    score, slots = align("email {name} about {subject}", "Email Suyash about the budget")
    assert score == 1.0 and slots == {"name": "Suyash", "subject": "the budget"}


def test_align_tolerates_filler_and_plurals_but_not_other_requests():
    assert align("archive this message", "archive the messages")[0] >= 0.82
    assert align("search for {query}", "open settings")[0] < 0.5
    assert align("{query}", "anything") is None  # a template needs a literal word


def test_infer_slots_names_values_from_context():
    assert infer_slots("search for cute cats", ["cute cats"]) == {"query": "cute cats"}
    assert infer_slots("email Suyash about budget", ["Suyash", "budget"]) == {"name": "Suyash", "subject": "budget"}
    assert infer_slots("type hello there", ["hello there"]) == {"text": "hello there"}
    assert infer_slots("archive it", ["something else"]) == {}
    assert template_from("Email Suyash about budget", {"name": "Suyash", "subject": "budget"}) == "email {name} about {subject}"


# -- recording and storage ----------------------------------------------------


def test_record_success_writes_readable_yaml_and_replays_with_new_value():
    t = search_table()
    entry = record_success("search for cute cats", "firefox", search_steps(t))
    assert entry is not None and entry.intent == "search for {query}"
    raw = yaml.safe_load(appmaps.map_path("firefox").read_text())
    assert raw["app"] == "firefox" and raw["version"] == 1
    steps = raw["entries"][0]["steps"]
    assert steps[0] == {"press": {"role": "entry", "name": "Search or enter address", "within": ["tool bar:navigation"]}}
    assert steps[1]["type"] == "{query}" and steps[2] == {"keys": "Return"}
    plan = match_plan("search for train times to Pune", "org.mozilla.firefox")
    assert plan is not None and plan.slots == {"query": "train times to Pune"} and plan.confidence == 1.0
    assert match_plan("search for dogs", "thunderbird") is None


def test_same_steps_new_phrase_becomes_alias_and_same_intent_updates():
    t = search_table()
    record_success("search for cats", "firefox", search_steps(t, "cats"))
    e = record_success("look up dogs", "firefox", search_steps(t, "dogs"))
    m = appmaps.load_map("firefox")
    assert len(m.entries) == 1 and e.aliases == ["look up {query}"]
    plan = match_plan("look up the weather", "firefox")
    assert plan is not None and plan.entry.id == m.entries[0].id and plan.slots == {"query": "the weather"}
    e = record_success("search for owls", "firefox", search_steps(t, "owls"))
    assert len(appmaps.load_map("firefox").entries) == 1 and e.stats["ok"] == 3


def test_secrets_and_password_fields_are_never_recorded():
    t = search_table()
    pw = Element(9, "password text", "Password")
    assert record_success("log in", "firefox", [ExecutedStep("type", element=pw, table=t, text="hunter2")]) is None
    secret = "sk-abcdefghijklmnopqrstuvwxyz123456"
    assert record_success("paste my key", "firefox", [ExecutedStep("type", element=t.get(2), table=t, text=secret)]) is None
    assert not appmaps.map_path("firefox").exists()


def test_unlocatable_step_drops_the_whole_recording():
    assert record_success("click it", "firefox", [ExecutedStep("press")]) is None


def test_pixel_step_is_relative_to_window_and_flagged():
    t = ElementTable([], app="gimp")
    ex = ExecutedStep("click", table=t, point=(150, 250), window=(100, 200, 500, 500))
    e = record_success("tap the canvas corner", "gimp", [ex])
    assert e.steps[0].action == "click_at" and e.steps[0].at == (0.1, 0.1) and e.low_confidence
    assert appmaps.load_map("gimp").entries[0].steps[0].low_confidence


def test_pixel_click_on_an_element_is_upgraded_to_a_locator():
    t = search_table()
    e = record_success("press go", "firefox", [ExecutedStep("click", table=t, point=(615, 10))])
    assert e.steps[0].action == "press" and e.steps[0].target.name == "Go"


def test_bad_map_entries_are_skipped_not_fatal():
    path = appmaps.map_path("kate")
    path.write_text(yaml.safe_dump({"app": "kate", "entries": [
        {"intent": "save", "steps": [{"keys": "ctrl+s"}]},
        {"intent": "broken", "steps": [{"teleport": 1}]},
        {"intent": "", "steps": []},
    ]}))
    m = appmaps.load_map("kate")
    assert [e.intent for e in m.entries] == ["save"] and len(m.errors) == 2
    with pytest.raises(appmaps.AppMapError):
        AppMap.from_yaml("app: x\nversion: 99\n")


def test_forget_and_find_entry():
    t = search_table()
    record_success("search for cats", "firefox", search_steps(t, "cats"))
    assert appmaps.find_entry("search for {query}", "firefox") is not None
    assert appmaps.find_entry("search-for-query") is not None
    assert appmaps.forget("firefox", "search for {query}") == 1
    assert appmaps.load_map("firefox").entries == []


# -- locating ---------------------------------------------------------------


def test_locate_roles_names_counts_and_ambiguity():
    t = ElementTable([
        Element(1, "page tab", "Inbox (3)"),
        Element(2, "push button", "Reply", rect=(0, 0, 10, 10)),
        Element(3, "push button", "Reply", rect=(0, 50, 10, 10)),
    ])
    el, score, _ = locate(t, Locator("tab", "Inbox (12)"))
    assert el.id == 1 and score == 1.0
    el, _, why = locate(t, Locator("button", "Reply"))
    assert el is None and why.startswith("ambiguous")
    el, _, _ = locate(t, Locator("button", "Reply", index=1))
    assert el.id == 3
    el, _, why = locate(t, Locator("button", "Forward"))
    assert el is None and why.startswith("not_found")


def test_ancestors_break_ties_between_equal_names():
    t = ElementTable([
        Element(1, "dialog", "Compose", rect=(0, 0, 400, 400)),
        Element(2, "push button", "Send", rect=(10, 10, 40, 20)),
        Element(3, "panel", "Chat", rect=(500, 0, 300, 300)),
        Element(4, "push button", "Send", rect=(510, 10, 40, 20)),
    ])
    loc = appmaps.locator_for(t.get(4), t)
    assert loc.within == ("panel:chat",) and loc.index == 1
    el, _, _ = locate(t, Locator("button", "Send", ("panel:chat",)))
    assert el.id == 4


def test_ancestors_from_index_and_named_paths():
    t = ElementTable([
        Element(1, "menu", "File", path=(0, 1)),
        Element(2, "menu item", "Save", path=(0, 1, 3)),
    ])
    assert appmaps.ancestors(t.get(2), t) == ("menu:file",)
    named = Element(3, "push button", "OK", path=(("dialog", "Prefs"), ("panel", "General"), ("push button", "OK")))
    assert appmaps.ancestors(named, t) == ("panel:general", "dialog:prefs")


# -- replay ----------------------------------------------------------------------


async def test_replay_runs_every_step_with_slots_and_settles(ctx):
    t = search_table()
    record_success("search for cats", "firefox", search_steps(t, "cats"))
    plan = match_plan("search for weather in Pune", "firefox")
    els, settle = FakeElements([t]), FakeSettle()
    out = await replay(ctx, plan, elements=els, settle=settle, gate=FakeGate(), keys_fn=no_keys)
    assert out.ok, out.reason
    assert els.acts == [(2, "press", None), (2, "type", "weather in Pune")]
    assert no_keys.sent == ["Return"] and len(settle.calls) == 2
    assert [s.action for s in out.executed] == ["press", "type", "keys"]
    st = appmaps.load_map("firefox").entries[0].stats
    assert st["uses"] == 1 and st["ok"] == 2 and st["streak_fails"] == 0


async def test_replay_stops_on_mismatch_and_heal_rewrites_the_map(ctx):
    t = search_table()
    record_success("search for cats", "firefox", search_steps(t, "cats"))
    plan = match_plan("search for dogs", "firefox")
    changed = ElementTable([Element(7, "entry", "Address bar", app="firefox")], app="firefox")
    out = await replay(ctx, plan, elements=FakeElements([changed]), settle=FakeSettle(), gate=None, keys_fn=no_keys)
    assert not out.ok and out.failed_at == 1 and out.reason.startswith("not_found")
    assert "Stopped at step 1" in out.handoff() and "dogs" in out.handoff()
    assert appmaps.load_map("firefox").entries[0].stats["streak_fails"] == 1
    # the planner finishes with the new field; the map heals
    fixed = [ExecutedStep("press", element=changed.get(7), table=changed),
             ExecutedStep("type", element=changed.get(7), table=changed, text="dogs"),
             ExecutedStep("keys", keys="Return")]
    healed = record_success("search for dogs", "firefox", fixed, heal=plan)
    m = appmaps.load_map("firefox")
    assert len(m.entries) == 1 and healed.id == plan.entry.id
    e = m.entries[0]
    assert e.steps[0].target.name == "Address bar" and e.steps[1].text == "{query}"
    assert e.stats["healed"] == 1 and e.stats["streak_fails"] == 0


async def test_replay_hands_back_partial_progress_on_stale_target(ctx):
    t = search_table()
    record_success("search for cats", "firefox", search_steps(t, "cats"))
    plan = match_plan("search for owls", "firefox")
    els = FakeElements([t], fail={2: "stale_target"})
    out = await replay(ctx, plan, elements=els, settle=FakeSettle(), gate=None, keys_fn=no_keys)
    assert not out.ok and out.reason == "stale_target" and out.failed_at == 1


async def test_replay_refuses_the_wrong_app(ctx):
    record_success("search for cats", "firefox", search_steps(search_table(), "cats"))
    plan = match_plan("search for owls", "firefox")
    out = await replay(ctx, plan, elements=FakeElements([search_table("thunderbird")]), settle=FakeSettle(), gate=None)
    assert not out.ok and "wrong app" in out.reason


async def test_safety_gate_deny_confirm_and_decline(ctx):
    t = search_table()
    record_success("search for cats", "firefox", search_steps(t, "cats"))
    plan = match_plan("search for owls", "firefox")
    out = await replay(ctx, plan, elements=FakeElements([t]), settle=FakeSettle(), gate=FakeGate("deny"), keys_fn=no_keys)
    assert not out.ok and "blocked by safety" in out.reason
    gate = FakeGate(lambda call, target: "confirm" if call["verb"] == "type" else "allow")
    out = await replay(ctx, plan, elements=FakeElements([t]), settle=FakeSettle(), gate=gate, keys_fn=no_keys)
    assert out.ok and ctx.asked and gate.seen[1]["args"]["text"] == "owls"
    assert len(gate.seen) == 2  # the keys step is checked by REGISTRY.call (press_keys), not twice

    async def no(prompt, risk):
        return False

    ctx.confirm_fn = no
    ctx._approved.clear()
    out = await replay(ctx, plan, elements=FakeElements([t]), settle=FakeSettle(), gate=gate, keys_fn=no_keys)
    assert not out.ok and "declined" in out.reason and out.failed_at == 2


async def test_dry_run_acts_on_nothing(ctx):
    t = search_table()
    record_success("search for cats", "firefox", search_steps(t, "cats"))
    plan = match_plan("search for owls", "firefox")
    ctx.dry_run = True
    els = FakeElements([t])
    out = await replay(ctx, plan, elements=els, settle=FakeSettle(), gate=None, keys_fn=no_keys)
    assert out.ok and els.acts == [] and no_keys.sent == []
    assert out.reports[0].description.startswith("[dry-run]")


async def test_pixel_step_only_finds_the_element_under_the_point(ctx):
    t = search_table()
    e = MapEntry("press go", [MapStep("click_at", at=(0.775, 0.5), low_confidence=True)])
    plan = appmaps.ReplayPlan("firefox", e, {}, 0.9)
    els = FakeElements([t])
    out = await replay(ctx, plan, elements=els, settle=FakeSettle(), gate=None, window_rect=lambda: (0, 0, 800, 40),
                       record_outcome=False)
    assert out.ok and els.acts == [(3, "press", None)]
    out = await replay(ctx, plan, elements=els, settle=FakeSettle(), gate=None, window_rect=lambda: None,
                       record_outcome=False)
    assert not out.ok


async def test_missing_elements_backend_hands_back(ctx, monkeypatch):
    t = search_table()
    record_success("search for cats", "firefox", search_steps(t, "cats"))
    plan = match_plan("search for owls", "firefox")
    monkeypatch.setattr(appmaps, "_load_default", lambda name: None)
    out = await replay(ctx, plan, keys_fn=no_keys)
    assert not out.ok and out.reason == "element reader unavailable"


def test_repeated_failures_disable_an_entry_until_healed():
    t = search_table()
    record_success("search for cats", "firefox", search_steps(t, "cats"))
    plan = match_plan("search for owls", "firefox")
    for _ in range(appmaps.DISABLE_AFTER_FAILS):
        appmaps._note_outcome(plan, ok=False)
    assert match_plan("search for owls", "firefox") is None
    record_success("search for owls", "firefox", search_steps(t, "owls"), heal=plan)
    assert match_plan("search for owls", "firefox") is not None


def test_matching_is_fast_with_a_full_map():
    t = search_table()
    m = AppMap("firefox")
    for i in range(appmaps.MAX_ENTRIES):
        e = appmaps.build_entry(f"open bookmark number{i} for {{query}}".replace("{query}", "cats"), search_steps(t, "cats"))
        e.id = f"e{i}"
        m.entries.append(e)
    started = time.perf_counter()
    plan = match_plan("open bookmark number150 for dogs", "firefox", maps=[m])
    elapsed = time.perf_counter() - started
    assert plan is not None and plan.entry.id == "e150" and plan.slots == {"query": "dogs"}
    assert elapsed < 1.0


def test_executed_from_command_duck_types_line_commands():
    t = search_table()
    cmd = type("Command", (), {"verb": "click", "args": [3], "raw": "click #3"})()
    ex = appmaps.executed_from_command(cmd, t)
    assert ex.action == "press" and ex.element.name == "Go"
    cmd = type("Command", (), {"verb": "type", "args": {"id": 2, "text": "hi"}, "raw": ""})()
    assert appmaps.executed_from_command(cmd, t).text == "hi"
    cmd = type("Command", (), {"verb": "key", "args": ["ctrl+l"], "raw": ""})()
    assert appmaps.executed_from_command(cmd, t).keys == "ctrl+l"
    cmd = type("Command", (), {"verb": "scroll", "args": [], "raw": ""})()
    assert appmaps.executed_from_command(cmd, t) is None


def test_prompt_snippet_lists_paths_for_the_app():
    record_success("search for cats", "firefox", search_steps(search_table(), "cats"))
    snip = appmaps.prompt_snippet("firefox")
    assert "search for {query}" in snip and "replay_app_map" in snip
    assert appmaps.prompt_snippet("gimp") == ""


def test_cli_list_show_match_forget(capsys):
    record_success("search for cats", "firefox", search_steps(search_table(), "cats"))
    assert appmaps.main(["maps", "list"]) == 0
    assert "firefox" in capsys.readouterr().out
    assert appmaps.main(["show", "firefox", "search for {query}"]) == 0
    assert "Search or enter address" in capsys.readouterr().out
    assert appmaps.main(["match", "firefox", "search for owls"]) == 0
    assert "query='owls'" in capsys.readouterr().out
    assert appmaps.main(["forget", "firefox"]) == 0
    assert appmaps.main(["list", "firefox"]) == 0
    assert "No saved paths" in capsys.readouterr().out


def test_disabled_by_config(monkeypatch):
    from incanta.config import reset_config

    monkeypatch.setenv("INCANTA__APPMAPS__ENABLED", "false")
    reset_config()
    assert record_success("search for cats", "firefox", search_steps(search_table(), "cats")) is None
    assert match_plan("search for cats", "firefox") is None
