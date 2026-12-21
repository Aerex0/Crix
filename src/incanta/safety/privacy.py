"""What of your screen may leave the machine, and where it may go.

Four guards, all applied before anything reaches a model:

* **Password fields are never sent.** ``filter_elements`` drops password
  fields (AT-SPI ``password text`` or the ``protected`` state) and everything
  under them from element tables, and hides values that look like secrets.
  ``split_sensitive`` also returns their rectangles so frames can black them out.
* **Black-out.** ``blackout`` paints rectangles black in a model frame (a
  ``Frame`` with JPEG bytes, or a PIL image): password fields, plus the windows
  of apps listed in ``privacy.hide_apps`` (password managers by default).
* **Private mode.** With ``privacy.private_app`` set (or ``set_private``), frames
  may show only that app's window. Anything else fails closed: ``prepare_frame``
  raises ``PrivacyBlocked`` rather than sending a wider picture.
* **Consent.** The first time a frame would go to a hosted provider, the user is
  asked once, naming who receives it ("Your screen goes to OpenRouter → Google").
  Local providers (Ollama, anything on localhost) never ask. Answers are kept in
  ``<state_dir>/privacy.json``; ``incanta privacy`` shows or resets them.
"""

from __future__ import annotations

import argparse
import copy
import dataclasses
import io
import ipaddress
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Iterable, Sequence
from urllib.parse import urlparse

log = logging.getLogger("incanta.safety.privacy")

Rect = tuple[int, int, int, int]  # x, y, width, height in screen pixels

DEFAULT_HIDE_APPS = (
    "keepassxc", "org.keepassxc.keepassxc", "bitwarden", "1password", "enpass", "secrets",
    "org.gnome.world.secrets", "seahorse", "org.gnome.seahorse.application", "kwalletmanager5",
    "kwalletmanager", "proton-pass", "authenticator", "com.belmoussaoui.authenticator",
)
HIDDEN = "[hidden]"


class PrivacyBlocked(Exception):
    """A frame may not be sent (private mode mismatch, or consent refused)."""


def _cfg(key: str, default: Any) -> Any:
    try:
        from incanta.config import get_config

        return get_config().get(key, default)
    except Exception:  # noqa: BLE001
        return default


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


# ---------------------------------------------------------------------------
# Element tables
# ---------------------------------------------------------------------------

_SENSITIVE_NAME = re.compile(
    r"(?i)pass(word|code|phrase|wort)?\b|\bpin\b|\botp\b|one[- ]time code|verification code|security code|"
    r"\bcvv\b|\bcvc\b|card number|secret|token|api[ _-]?key|private key|recovery|seed phrase|"
    r"contraseña|mot de passe|kennwort|senha|पासवर्ड"
)


def is_password_field(el: Any) -> bool:
    role = str(_get(el, "role", "") or "").lower()
    states = {str(s).lower() for s in (_get(el, "states", None) or ())}
    return role == "password text" or "protected" in states


def _under(path: Sequence[Any] | None, roots: list[tuple]) -> bool:
    if not path:
        return False
    p = tuple(path)
    return any(len(r) < len(p) and p[: len(r)] == r for r in roots)


def _with_value(el: Any, value: str | None) -> Any:
    if isinstance(el, dict):
        return {**el, "value": value}
    if dataclasses.is_dataclass(el) and not isinstance(el, type):
        return dataclasses.replace(el, value=value)
    try:
        clone = copy.copy(el)
        setattr(clone, "value", value)
        return clone
    except Exception:  # noqa: BLE001
        return el


def _hide_value(el: Any) -> bool:
    value = _get(el, "value")
    if not value:
        return False
    from incanta.safety.gate import secret_in

    return bool(_SENSITIVE_NAME.search(str(_get(el, "name", "") or ""))) or secret_in(str(value)) is not None


def split_sensitive(elements: Iterable[Any]) -> tuple[list[Any], list[Rect]]:
    """Drop password fields and their children; return (kept, their rects).

    Values of fields named like credentials, and values that look like API
    keys or tokens, are replaced with ``[hidden]`` in the kept elements.
    """
    els = list(elements)
    roots = [tuple(_get(e, "path")) for e in els if is_password_field(e) and _get(e, "path")]
    kept: list[Any] = []
    rects: list[Rect] = []
    for e in els:
        if is_password_field(e):
            r = _get(e, "rect")
            if r and len(r) == 4:
                rects.append(tuple(int(v) for v in r))  # type: ignore[arg-type]
            continue
        if _under(_get(e, "path"), roots):
            continue
        kept.append(_with_value(e, HIDDEN) if _hide_value(e) else e)
    return kept, rects


def filter_elements(elements: Iterable[Any]) -> list[Any]:
    """Element table rows safe to show a model (see ``split_sensitive``)."""
    return split_sensitive(elements)[0]


# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------

def hide_apps() -> set[str]:
    apps = _cfg("privacy.hide_apps", None)
    return {str(a).lower() for a in (DEFAULT_HIDE_APPS if apps is None else apps)}


def _app_matches(app_id: str, names: set[str]) -> bool:
    a = (app_id or "").lower()
    return bool(a) and (a in names or a.rsplit(".", 1)[-1] in names)


def _win_rect(w: Any) -> Rect:
    return (int(_get(w, "x", 0) or 0), int(_get(w, "y", 0) or 0),
            int(_get(w, "width", 0) or 0), int(_get(w, "height", 0) or 0))


def subtract(r: Rect, cut: Rect) -> list[Rect]:
    """``r`` minus ``cut``, as up to four rectangles."""
    x, y, w, h = r
    cx, cy, cw, ch = cut
    ix0, iy0, ix1, iy1 = max(x, cx), max(y, cy), min(x + w, cx + cw), min(y + h, cy + ch)
    if ix0 >= ix1 or iy0 >= iy1:
        return [r]
    out = [(x, y, w, iy0 - y), (x, iy1, w, y + h - iy1), (x, iy0, ix0 - x, iy1 - iy0), (ix1, iy0, x + w - ix1, iy1 - iy0)]
    return [o for o in out if o[2] > 0 and o[3] > 0]


def sensitive_window_rects(windows: Iterable[Any], apps: set[str] | None = None) -> list[Rect]:
    """Visible parts of windows of hidden apps on the focused window's workspace.

    The focused window is on top, so a hidden app behind it only loses the
    part that sticks out; a hidden app that *is* focused is blacked out whole.
    """
    names = hide_apps() if apps is None else {a.lower() for a in apps}
    wins = list(windows)
    focused = next((w for w in wins if _get(w, "focused")), None)
    ws = _get(focused, "workspace") if focused is not None else None
    out: list[Rect] = []
    for w in wins:
        if not _app_matches(str(_get(w, "app_id", "") or ""), names) or (_get(w, "extra") or {}).get("hidden"):
            continue
        if ws is not None and _get(w, "workspace") not in (None, ws) and not _get(w, "focused"):
            continue
        rect = _win_rect(w)
        if focused is not None and w is not focused and not _get(w, "floating"):
            out += subtract(rect, _win_rect(focused))
        else:
            out.append(rect)
    return [r for r in out if r[2] > 0 and r[3] > 0]


# ---------------------------------------------------------------------------
# Frames
# ---------------------------------------------------------------------------

def _to_image_rect(r: Rect, origin: tuple[int, int], scale: float, size: tuple[int, int]) -> tuple[int, int, int, int] | None:
    x0 = int((r[0] - origin[0]) * scale) - 2
    y0 = int((r[1] - origin[1]) * scale) - 2
    x1 = int((r[0] + r[2] - origin[0]) * scale + 0.999) + 2
    y1 = int((r[1] + r[3] - origin[1]) * scale + 0.999) + 2
    x0, y0, x1, y1 = max(0, x0), max(0, y0), min(size[0], x1), min(size[1], y1)
    return (x0, y0, x1, y1) if x0 < x1 and y0 < y1 else None


def _paint(img: Any, rects: Iterable[Rect], origin: tuple[int, int], scale: float) -> int:
    from PIL import ImageDraw

    draw = ImageDraw.Draw(img)
    n = 0
    for r in rects:
        box = _to_image_rect(r, origin, scale, img.size)
        if box:
            draw.rectangle((box[0], box[1], box[2] - 1, box[3] - 1), fill=(0, 0, 0))
            n += 1
    return n


def blackout(frame: Any, rects: Iterable[Rect], *, origin: tuple[int, int] | None = None,
             scale: float | None = None, quality: int = 70) -> Any:
    """Paint screen-pixel ``rects`` black in a ``Frame`` (JPEG) or a PIL image.

    Rects are in screen pixels; the frame's ``origin`` and ``scale`` map them
    (``frame_px = (screen_px - origin) * scale``), padded by 2 px so edges and
    JPEG ringing do not leak. A PIL image is painted in place and returned; a
    Frame comes back as a new Frame with new JPEG bytes. Nothing to paint
    returns the input untouched.
    """
    rects = [r for r in rects if r and r[2] > 0 and r[3] > 0]
    if not rects:
        return frame
    jpeg = _get(frame, "jpeg")
    if jpeg is None:  # a PIL image
        _paint(frame, rects, origin or (0, 0), 1.0 if scale is None else scale)
        return frame
    from PIL import Image

    img = Image.open(io.BytesIO(jpeg)).convert("RGB")
    org = origin or tuple(_get(frame, "origin", (0, 0)) or (0, 0))
    sc = scale if scale is not None else float(_get(frame, "scale", 1.0) or 1.0)
    if not _paint(img, rects, org, sc):  # type: ignore[arg-type]
        return frame
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    if dataclasses.is_dataclass(frame) and not isinstance(frame, type):
        return dataclasses.replace(frame, jpeg=buf.getvalue())
    clone = copy.copy(frame)
    clone.jpeg = buf.getvalue()
    return clone


# ---------------------------------------------------------------------------
# Private mode
# ---------------------------------------------------------------------------

def private_app(ctx: Any = None) -> str | None:
    """The only app frames may show, or None when private mode is off."""
    st = getattr(ctx, "state", None) if ctx is not None else None
    if isinstance(st, dict) and "private_app" in st:
        return st["private_app"] or None
    app = _cfg("privacy.private_app", "")
    return str(app).lower() if app else None


def set_private(ctx: Any, app: str | None) -> None:
    """Turn private mode on for ``app`` (or off with None) for this session."""
    ctx.state["private_app"] = (app or "").lower() or None
    ctx.emit("privacy", private_app=ctx.state["private_app"])


def frame_allowed(ctx: Any, window: Any) -> tuple[bool, str]:
    """May a frame of ``window`` be sent? Fails closed in private mode."""
    app = private_app(ctx)
    if not app:
        return True, ""
    if window is None:
        return False, f"private mode ({app}): no window to crop to"
    if not _app_matches(str(_get(window, "app_id", "") or ""), {app}):
        return False, f"private mode: only {app} may be seen, not {_get(window, 'app_id', '?')}"
    return True, ""


def prepare_frame(ctx: Any, frame: Any, *, window: Any = None, windows: Iterable[Any] | None = None,
                  elements: Iterable[Any] | None = None) -> Any:
    """Apply private mode and the black-outs to a model frame.

    ``window`` is the window the frame shows (window-cropped frames), or the
    focused window; ``windows`` the visible ones (for hidden apps);
    ``elements`` the raw element table (for password rects).
    Raises ``PrivacyBlocked`` when the frame may not be sent at all.
    """
    ok, why = frame_allowed(ctx, window)
    if not ok:
        raise PrivacyBlocked(why)
    rects: list[Rect] = []
    if elements is not None:
        rects += split_sensitive(elements)[1]
    if windows is not None:
        rects += sensitive_window_rects(windows)
    elif window is not None and _app_matches(str(_get(window, "app_id", "") or ""), hide_apps()):
        rects.append(_win_rect(window))
    return blackout(frame, rects)


def guard_frame(ctx: Any, frame: Any) -> Any:
    """``prepare_frame`` with what the desktop knows right now: the focused and
    visible windows and the last element table. Raises ``PrivacyBlocked``."""
    window = None
    windows = None
    try:
        from incanta.desktop import get_desktop

        desk = get_desktop()
        window = desk.active_window()
        if hide_apps():
            windows = desk.list_windows()
    except Exception:  # noqa: BLE001 - no adapter: private mode still fails closed below
        log.debug("no window info for the privacy pass", exc_info=True)
    st = getattr(ctx, "state", None) if ctx is not None else None
    table = st.get("element_table") if isinstance(st, dict) else None
    elements = _get(table, "elements", None) if table is not None else None
    return prepare_frame(ctx, frame, window=window, windows=windows, elements=elements)


# ---------------------------------------------------------------------------
# Consent
# ---------------------------------------------------------------------------

PROVIDER_NAMES = {
    "openrouter": "OpenRouter", "opencode": "OpenCode Zen", "opencode-go": "OpenCode Go", "gemini": "Google",
    "groq": "Groq", "openai": "OpenAI", "anthropic": "Anthropic", "deepseek": "DeepSeek", "mistral": "Mistral",
    "ollama": "Ollama (this computer)", "custom": "a custom endpoint",
}
VENDOR_NAMES = {
    "google": "Google", "meta-llama": "Meta", "meta": "Meta", "openai": "OpenAI", "anthropic": "Anthropic",
    "mistralai": "Mistral", "deepseek": "DeepSeek", "qwen": "Alibaba (Qwen)", "z-ai": "Zhipu (GLM)",
    "zhipu": "Zhipu (GLM)", "moonshotai": "Moonshot (Kimi)", "x-ai": "xAI", "nvidia": "NVIDIA",
    "microsoft": "Microsoft", "cohere": "Cohere", "amazon": "Amazon", "minimax": "MiniMax", "baidu": "Baidu",
    "tencent": "Tencent", "nousresearch": "Nous Research", "thudm": "Zhipu (GLM)", "ai21": "AI21",
}
LOCAL_PROVIDERS = {"ollama", "lmstudio", "llamacpp", "llama.cpp", "vllm-local", "local"}


def is_local(provider: str, base_url: str = "") -> bool:
    """True when frames stay on this machine (or the private network)."""
    if (provider or "").lower() in LOCAL_PROVIDERS and not base_url:
        return True
    host = urlparse(base_url).hostname if base_url else None
    if not host:
        return (provider or "").lower() in LOCAL_PROVIDERS
    if host in ("localhost",) or host.endswith(".local") or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


ROUTERS = {"openrouter", "opencode", "opencode-go", "custom"}


def provider_label(provider: str, model: str = "") -> str:
    """Who receives the frame: "OpenRouter → Google" for a router passing it
    on to the model's maker, just "Groq" for a provider hosting the model itself."""
    prov_id = (provider or "").lower()
    prov = PROVIDER_NAMES.get(prov_id, provider or "an unknown provider")
    vendor = model.split("/", 1)[0].lower() if "/" in (model or "") else ""
    who = VENDOR_NAMES.get(vendor, vendor)
    if prov_id in ROUTERS and who and who != prov:
        return f"{prov} → {who}"
    return prov


def consent_key(provider: str, model: str = "") -> str:
    """One answer per receiver: per provider, and per model maker behind a router."""
    routed = (provider or "").lower() in ROUTERS
    vendor = model.split("/", 1)[0].lower() if routed and "/" in (model or "") else ""
    return f"{(provider or '?').lower()}:{vendor}" if vendor else (provider or "?").lower()


def consent_path() -> Path:
    try:
        from incanta.config import get_config

        return Path(get_config().state_dir) / "privacy.json"
    except Exception:  # noqa: BLE001
        from incanta.config import _state_dir

        return _state_dir() / "privacy.json"


def _load() -> dict[str, Any]:
    try:
        data = json.loads(consent_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data: dict[str, Any]) -> None:
    path = consent_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def consents() -> dict[str, dict[str, Any]]:
    return dict(_load().get("screen", {}))


def record_consent(provider: str, model: str, granted: bool) -> None:
    data = _load()
    data.setdefault("screen", {})[consent_key(provider, model)] = {
        "granted": bool(granted), "label": provider_label(provider, model), "ts": int(time.time()),
    }
    _save(data)


def reset_consent(key: str | None = None) -> int:
    """Forget one answer (by key or provider name) or all. Returns how many were removed."""
    data = _load()
    screen = data.get("screen", {})
    if key is None:
        n = len(screen)
        data["screen"] = {}
    else:
        k = key.lower()
        drop = [x for x in screen if x == k or x.split(":", 1)[0] == k]
        for x in drop:
            screen.pop(x)
        n = len(drop)
    _save(data)
    return n


async def ensure_consent(ctx: Any, provider: str, model: str = "", base_url: str = "") -> bool:
    """Ask once before the first frame goes to a hosted provider.

    Local providers pass without asking. A stored answer is reused; a "no" is
    remembered too, so the user is not nagged (``incanta privacy reset``
    asks again). Returns whether frames may go there.
    """
    if is_local(provider, base_url) or not bool(_cfg("privacy.ask_consent", True)):
        return True
    key = consent_key(provider, model)
    stored = consents().get(key)
    if stored is not None:
        return bool(stored.get("granted"))
    label = provider_label(provider, model)
    prompt = f"Your screen goes to {label}. Send screenshots there from now on?"
    granted = bool(await ctx.confirm(prompt, 2))
    if getattr(ctx, "origin", "") not in ("bench", "test"):
        record_consent(provider, model, granted)
    ctx.emit("privacy", consent=key, granted=granted, label=label)
    return granted


async def require_consent(ctx: Any, provider: str, model: str = "", base_url: str = "") -> None:
    if not await ensure_consent(ctx, provider, model, base_url):
        raise PrivacyBlocked(f"screen sharing with {provider_label(provider, model)} was declined")


# ---------------------------------------------------------------------------
# CLI: incanta privacy [show | reset [provider]]
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="incanta privacy", description="Who may see your screen.")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("show", help="list screen-sharing answers (default)")
    r = sub.add_parser("reset", help="forget answers so Incanta asks again")
    r.add_argument("provider", nargs="?", help="only this provider (e.g. openrouter)")
    ns = p.parse_args(argv or [])
    if ns.cmd == "reset":
        n = reset_consent(ns.provider)
        print(f"Forgot {n} answer{'s' if n != 1 else ''}. Incanta will ask again before sending your screen.")
        return 0
    rows = consents()
    print(f"Screen-sharing answers ({consent_path()}):")
    if not rows:
        print("  none yet: Incanta asks the first time a screenshot would leave this computer.")
    for key, v in sorted(rows.items()):
        when = time.strftime("%Y-%m-%d", time.localtime(v.get("ts", 0)))
        print(f"  {'allowed' if v.get('granted') else 'refused':8} {v.get('label', key)}  [{key}, {when}]")
    app = private_app()
    print(f"Private mode: {'only ' + app if app else 'off'}")
    print(f"Always hidden: {', '.join(sorted(hide_apps())) or 'nothing'}")
    return 0
