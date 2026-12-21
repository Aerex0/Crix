
import pytest

from incanta.config import reset_config
from incanta.core.context import ToolContext


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Every test gets its own state dir, trash and home-ish data dir."""
    state = tmp_path / "state"
    data = tmp_path / "data"
    monkeypatch.setenv("INCANTA__PATHS__STATE_DIR", str(state))
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    monkeypatch.setenv("INCANTA_CONFIG", str(tmp_path / "none.toml"))
    reset_config()
    import incanta.safety.shell as sh

    monkeypatch.setattr(sh, "_LOGIN_PATH", "")  # don't spawn a login shell in tests
    yield tmp_path
    reset_config()


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Point $HOME at a temp dir (so trash/rm rewriting treats it as the user's files)."""
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("XDG_DATA_HOME", str(h / ".local/share"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(h / ".config"))
    return h


class Asker:
    """confirm_fn that records prompts and answers from a script."""

    def __init__(self, answer=True):
        self.answer = answer
        self.prompts = []

    async def __call__(self, prompt, risk):
        self.prompts.append((prompt, risk))
        return self.answer


@pytest.fixture
def asker():
    return Asker(True)


@pytest.fixture
def ctx(asker):
    return ToolContext(confirm_fn=asker, mode="normal", origin="test", audit_path=None)


class FakeRun:
    """Replacement for incanta.system._util.run: maps argv prefixes to (rc, out)."""

    def __init__(self, table=None):
        self.table = dict(table or {})
        self.calls = []

    def __call__(self, argv, timeout=10, input=None, env=None):
        from incanta.system._util import Proc

        argv = list(argv)
        self.calls.append(argv)
        best = None
        for key, val in self.table.items():
            k = key.split() if isinstance(key, str) else list(key)
            if argv[: len(k)] == k and (best is None or len(k) > len(best[0])):
                best = (k, val)
        if best is None:
            return Proc(0, "", "")
        val = best[1]
        if callable(val):
            val = val(argv)
        if isinstance(val, str):
            return Proc(0, val, "")
        rc, out = val[:2]
        return Proc(rc, out, val[2] if len(val) > 2 else "")


@pytest.fixture
def fake(monkeypatch):
    """fake.table[...] = output. All programs 'exist'."""
    from incanta.system import _util

    fr = FakeRun()
    monkeypatch.setattr(_util, "run", fr)
    monkeypatch.setattr(_util, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(_util, "spawn", lambda argv, env=None: fr.calls.append(["SPAWN", *argv]) or 4242)
    return fr
