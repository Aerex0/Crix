import io
from dataclasses import dataclass

import pytest
from PIL import Image

from incanta.safety import privacy

from conftest import El


@dataclass(frozen=True)
class Frame:
    jpeg: bytes
    width: int
    height: int
    t: float = 0.0
    seq: int = 0
    scale: float = 1.0
    origin: tuple = (0, 0)


@dataclass
class Win:
    title: str
    app_id: str
    x: int = 0
    y: int = 0
    width: int = 0
    height: int = 0
    workspace: int | None = 1
    focused: bool = False
    floating: bool = False
    extra: dict | None = None


def _frame(w=200, h=100, color=(255, 255, 255), **kw):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "JPEG", quality=95)
    return Frame(buf.getvalue(), w, h, **kw)


def _px(frame, x, y):
    return Image.open(io.BytesIO(frame.jpeg)).convert("RGB").getpixel((x, y))


def _dark(p):
    return sum(p) < 60


def test_password_fields_and_children_are_dropped():
    els = [
        El(1, "entry", "User", value="me", path=(0, 1)),
        El(2, "password text", "Password", value="hunter2", rect=(5, 5, 50, 10), path=(0, 2)),
        El(3, "text", "", value="hunter2", path=(0, 2, 0)),
        El(4, "entry", "Pin", value="1234", states=frozenset({"protected"}), rect=(1, 1, 2, 2), path=(0, 3)),
        El(5, "push button", "Sign in", path=(0, 4)),
    ]
    kept, rects = privacy.split_sensitive(els)
    assert [e.id for e in kept] == [1, 5]
    assert rects == [(5, 5, 50, 10), (1, 1, 2, 2)]
    assert "hunter2" not in repr(privacy.filter_elements(els))


def test_secret_looking_values_are_hidden():
    els = [El(1, "entry", "API key", value="abc"), El(2, "text", "Notes", value="token sk-or-v1-abcdefghijklmnop12345"),
           {"role": "entry", "name": "Search", "value": "cats"}]
    kept = privacy.filter_elements(els)
    assert kept[0].value == privacy.HIDDEN and kept[1].value == privacy.HIDDEN and kept[2]["value"] == "cats"


def test_blackout_frame_maps_screen_rects():
    f = _frame(origin=(1000, 500), scale=0.5)
    out = privacy.blackout(f, [(1100, 540, 40, 40)])  # → frame px (50,20)-(70,40)
    assert out is not f and out.width == f.width
    assert _dark(_px(out, 60, 30)) and not _dark(_px(out, 150, 80)) and not _dark(_px(out, 10, 10))


def test_blackout_pil_image_and_noop():
    img = Image.new("RGB", (50, 50), (255, 255, 255))
    assert privacy.blackout(img, [(10, 10, 10, 10)]) is img and _dark(img.getpixel((15, 15)))
    f = _frame()
    assert privacy.blackout(f, []) is f
    assert privacy.blackout(f, [(5000, 5000, 10, 10)]) is f  # off-frame


def test_subtract():
    assert privacy.subtract((0, 0, 100, 100), (200, 200, 10, 10)) == [(0, 0, 100, 100)]
    parts = privacy.subtract((0, 0, 100, 100), (0, 0, 60, 100))
    assert parts == [(60, 0, 40, 100)]
    assert privacy.subtract((0, 0, 10, 10), (0, 0, 10, 10)) == []


def test_sensitive_windows_only_visible_parts():
    wins = [
        Win("Browser", "firefox", 0, 0, 100, 100, focused=True),
        Win("Vault", "org.keepassxc.KeePassXC", 50, 0, 100, 100),
        Win("Other ws vault", "keepassxc", 0, 0, 500, 500, workspace=2),
    ]
    assert privacy.sensitive_window_rects(wins) == [(100, 0, 50, 100)]
    wins[0].focused, wins[1].focused = False, True
    assert privacy.sensitive_window_rects(wins) == [(50, 0, 100, 100)]


def test_private_mode_fails_closed(make_ctx):
    ctx = make_ctx()
    assert privacy.frame_allowed(ctx, None) == (True, "")
    privacy.set_private(ctx, "Firefox")
    assert privacy.frame_allowed(ctx, Win("x", "firefox"))[0]
    assert not privacy.frame_allowed(ctx, Win("x", "discord"))[0]
    assert not privacy.frame_allowed(ctx, None)[0]
    with pytest.raises(privacy.PrivacyBlocked):
        privacy.prepare_frame(ctx, _frame(), window=Win("x", "discord"))
    privacy.set_private(ctx, None)
    assert privacy.frame_allowed(ctx, Win("x", "discord"))[0]


def test_prepare_frame_blacks_out_passwords(make_ctx):
    out = privacy.prepare_frame(make_ctx(), _frame(), window=Win("x", "firefox"),
                                elements=[El(1, "password text", "Password", rect=(20, 20, 30, 10))])
    assert _dark(_px(out, 30, 25)) and not _dark(_px(out, 150, 80))


def test_labels_and_locality():
    assert privacy.provider_label("openrouter", "google/gemini-2.5-flash:free") == "OpenRouter → Google"
    assert privacy.provider_label("groq", "openai/gpt-oss-120b") == "Groq"
    assert privacy.provider_label("gemini", "gemini-flash-latest") == "Google"
    assert privacy.is_local("ollama")
    assert privacy.is_local("custom", "http://192.168.1.5:8080/v1")
    assert privacy.is_local("custom", "http://localhost:1234/v1")
    assert not privacy.is_local("ollama", "https://ollama.example.com/v1")
    assert not privacy.is_local("openrouter", "https://openrouter.ai/api/v1")


async def test_consent_asked_once_and_stored(make_ctx, monkeypatch, tmp_path):
    monkeypatch.setattr(privacy, "consent_path", lambda: tmp_path / "privacy.json")
    prompts = []

    async def confirm_fn(prompt, risk):
        prompts.append(prompt)
        return True

    ctx = make_ctx()
    ctx.origin = "voice"
    ctx.confirm_fn = confirm_fn
    assert await privacy.ensure_consent(ctx, "openrouter", "google/gemini-2.5-flash")
    assert await privacy.ensure_consent(ctx, "openrouter", "google/gemini-2.5-pro")
    assert prompts == ["Your screen goes to OpenRouter → Google. Send screenshots there from now on?"]
    assert await privacy.ensure_consent(ctx, "ollama", "qwen2.5vl:7b")
    assert len(prompts) == 1
    assert privacy.consents()["openrouter:google"]["granted"] is True


async def test_consent_refusal_is_remembered_and_resettable(make_ctx, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(privacy, "consent_path", lambda: tmp_path / "privacy.json")
    calls = []

    async def confirm_fn(prompt, risk):
        calls.append(prompt)
        return False

    ctx = make_ctx()
    ctx.origin = "voice"
    ctx.confirm_fn = confirm_fn
    with pytest.raises(privacy.PrivacyBlocked):
        await privacy.require_consent(ctx, "groq", "meta-llama/llama-4-scout")
    assert not await privacy.ensure_consent(ctx, "groq", "x")
    assert len(calls) == 1
    assert privacy.main([]) == 0
    assert "refused" in capsys.readouterr().out
    assert privacy.main(["reset", "groq"]) == 0
    assert privacy.consents() == {}


class _Desk:
    def __init__(self, active, windows=()):
        self._active, self._windows = active, list(windows)

    def active_window(self):
        return self._active

    def list_windows(self):
        return self._windows


def test_guard_frame_blacks_out_password_fields_from_the_last_table(monkeypatch):
    import incanta.desktop as desktop
    from incanta.core.context import ToolContext

    win = Win("Login", "firefox", 0, 0, 200, 100, focused=True)
    monkeypatch.setattr(desktop, "get_desktop", lambda: _Desk(win, [win]))
    ctx = ToolContext()
    pw = El(1, "password text", "Password", rect=(20, 20, 60, 20))

    class T:
        elements = [pw]

    ctx.state["element_table"] = T()
    out = privacy.guard_frame(ctx, _frame())
    img = Image.open(io.BytesIO(out.jpeg)).convert("L")
    assert img.getpixel((50, 30)) < 40 and img.getpixel((150, 80)) > 200


def test_guard_frame_refuses_other_apps_in_private_mode(monkeypatch):
    import incanta.desktop as desktop
    from incanta.core.context import ToolContext

    monkeypatch.setattr(desktop, "get_desktop", lambda: _Desk(Win("Chat", "signal", 0, 0, 200, 100, focused=True)))
    ctx = ToolContext()
    privacy.set_private(ctx, "firefox")
    with pytest.raises(privacy.PrivacyBlocked):
        privacy.guard_frame(ctx, _frame())


async def test_screen_mode_gets_no_frame_when_private_mode_forbids_it(monkeypatch):
    import incanta.desktop as desktop
    from incanta.brain import observe
    from incanta.core.context import ToolContext
    from incanta.perception import capture

    async def frame(ctx, crop="window"):
        return privacy.guard_frame(ctx, _frame())

    monkeypatch.setattr(desktop, "get_desktop", lambda: _Desk(Win("Chat", "signal", 0, 0, 200, 100, focused=True)))
    monkeypatch.setattr(capture, "model_frame", frame)
    ctx = ToolContext()
    privacy.set_private(ctx, "firefox")
    assert await observe.latest_frame(ctx) is None
