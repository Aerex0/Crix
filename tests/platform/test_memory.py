from incanta.memory.retrieval import BM25, tokenize
from incanta.memory.store import MemoryStore, redact


def test_bm25_ranks_relevant_doc_first():
    docs = ["User prefers dark mode in every editor", "Favourite music is lofi hip hop",
            "Works on the Incanta voice assistant project", "Has a cat named Miso"]
    idx = BM25(docs)
    assert idx.top("what music do I like", k=1)[0][0] == 1
    assert idx.top("cat name", k=1)[0][0] == 3
    assert idx.top("unrelated zebra", k=3) == []


def test_tokenize_stems():
    assert tokenize("Preferences editors running") == ["preference", "editor", "runn"]


def test_redaction():
    s = redact("my api key is sk-abcdefghijklmnopqrstuv and password: hunter2 and ghp_" + "a" * 30)
    assert "sk-abc" not in s and "hunter2" not in s and "ghp_" not in s
    assert "password: [REDACTED]" in s
    assert redact("the verification code is 482913") .endswith("[REDACTED]")
    assert redact("I was born in 1994") == "I was born in 1994"


async def test_store_remember_recall_forget(tmp_path):
    st = MemoryStore(tmp_path / "mem")
    assert st.remember("Prefers lofi music while coding", "preference").startswith("Remembered")
    assert st.remember("prefers lofi music while coding", "preference").startswith("I already")
    st.remember("Sister is called Priya", "person")
    st.remember("Did a big refactor today", "session")  # daily note
    hits = await st.search("music coding")
    assert hits[0][0].text == "Prefers lofi music while coding"
    assert any("refactor" in e.text for e, _ in await st.search("refactor"))
    snippet = st.context_snippet(200)
    assert snippet.index("lofi") < snippet.index("Priya")  # preferences first
    removed = st.forget("Priya")
    assert [e.text for e in removed] == ["Sister is called Priya"]
    assert "Priya" not in st.file.read_text()


def test_context_snippet_capped(tmp_path):
    st = MemoryStore(tmp_path / "mem")
    for i in range(50):
        st.remember(f"Fact number {i} about some long topic that takes space", "general")
    assert len(st.context_snippet(300)) <= 300 + 40


def test_migrate_legacy(tmp_path):
    old = tmp_path / "old"
    (old / "memory").mkdir(parents=True)
    (old / "MEMORY.md").write_text("# Incanta Memory\n\n## Profile\n- (add stable user preferences here)\n- Uses Hyprland\n")
    (old / "memory" / "2026-04-09.md").write_text("# Memory Log\n\n- [10:00:00] category=general source=tool confidence=0.80\n  Likes tea\n")
    st = MemoryStore(tmp_path / "mem")
    assert "Imported 2" in st.migrate_legacy(old)
    assert [e.text for e in st.facts()] == ["Uses Hyprland"]
    assert any(e.text == "Likes tea" for e in st.notes())
    assert st.migrate_legacy(old) == "Already migrated."


async def test_memory_tools(ctx):
    import incanta.tools.memory  # noqa: F401
    from incanta.core.tools import REGISTRY

    r = await REGISTRY.call("remember", {"note": "Editor is neovim", "category": "preference"}, ctx)
    assert r.ok
    r = await REGISTRY.call("recall", {"query": "which editor"}, ctx)
    assert "neovim" in r.output
    r = await REGISTRY.call("forget", {"query": "neovim"}, ctx)
    assert "Forgot" in r.output and ctx.asked


async def test_summarize_session():
    from incanta.memory import get_store, summarize_session

    class FakeLLM:
        async def complete(self, prompt, system=None, **kw):
            assert "user:" in prompt
            return '{"summary": "Set up focus mode.", "facts": ["Likes 50 minute focus blocks"]}'

    msgs = [{"role": "user", "content": "start focus mode for 50 minutes please"},
            {"role": "assistant", "content": "Focus mode is on for 50 minutes."},
            {"role": "user", "content": "I always like 50 minute blocks, remember that"}]
    out = await summarize_session(msgs, llm=FakeLLM())
    assert "1 new fact" in out
    st = get_store()
    assert any("focus blocks" in e.text for e in st.facts())
    assert any("Set up focus mode" in e.text for e in st.notes())
