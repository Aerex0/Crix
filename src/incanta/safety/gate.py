"""Safety gate: allow, confirm or deny every UI step and tool call.

The gate is plain rules, so a weak or confused model cannot talk its way
past it. Order of checks, first match wins:

1. **Hard deny.** Typing a secret (API keys, tokens, private keys, the values
   of configured key variables); typing shell text into a terminal that the
   shell analyzer rates HIGH (``rm -rf ~``, ``curl | sh``): the terminal is a
   side door around ``run_command``, which can confirm and undo; a destructive
   tool aimed at a bare pronoun ("delete it") so the agent must say which.
2. **Always confirm.** Close and quit shortcuts for this desktop (plus the
   compositor's own kill/exit/lock binds when it reports them), Shift+Delete
   and Delete in a file manager, send shortcuts (Ctrl+Enter, Alt+S), Return or
   typed line breaks in a chat, mail or form field, anything in a terminal the
   analyzer rates above SAFE, and typing into password or payment fields.
3. **Risky-word floor.** A pressed element whose name, or whose dialog's text,
   reads as Send, Delete, Pay, Buy, Submit, Sign in, Transfer, Format...
   (English, es, fr, de, pt, it, ru, hi and a few CJK stems, through homoglyph,
   letter-spacing and leetspeak readings) confirms. Cancel / Back never do.
   A pixel click is mapped to the element under it first.
4. **Risk levels.** The tool's baseline risk (or the shell analyzer's) against
   the session mode. A risk the model claims never lowers anything.

Plain typing of one ordinary line into an ordinary named text field takes a
fast path straight after rule 2.

``check`` takes a line command (``Command(verb, args)``), a ``ToolCall``, or
anything shaped like either, plus the element it lands on. ``enforce`` turns a
verdict into the right question (a countdown on the overlay when the runtime
supports it) and raises ``PermissionDenied`` on a deny or a "no".
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Iterable, Literal

from incanta.core.tools import PermissionDenied, Risk
from incanta.safety import words

log = logging.getLogger("incanta.safety.gate")

Decision = Literal["allow", "confirm", "deny"]


@dataclass(frozen=True)
class Verdict:
    decision: Decision
    reason: str = ""
    risk: int = int(Risk.LOW)
    rule: str = ""

    @property
    def allowed(self) -> bool:
        return self.decision == "allow"

    @property
    def denied(self) -> bool:
        return self.decision == "deny"

    @property
    def needs_confirm(self) -> bool:
        return self.decision == "confirm"


def allow(reason: str = "", risk: int = Risk.LOW, rule: str = "level") -> Verdict:
    return Verdict("allow", reason, int(risk), rule)


def confirm(reason: str, risk: int = Risk.MEDIUM, rule: str = "") -> Verdict:
    return Verdict("confirm", reason, int(risk), rule)


def deny(reason: str, rule: str = "") -> Verdict:
    return Verdict("deny", reason, int(Risk.HIGH), rule)


@dataclass(frozen=True)
class ToolCall:
    """A tool call as the gate sees it (from JSON tool calling or a ``call`` line)."""

    name: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class UIStep:
    """One UI step, normalized from whatever command shape the caller has."""

    kind: str                       # press | type | click | key | scroll | wait | focus | done | other
    el_id: int | None = None
    text: str | None = None
    keys: tuple[frozenset[str], ...] = ()
    x: int | None = None
    y: int | None = None
    label: str | None = None        # the model's own words for the target ("the Send button")
    raw: str = ""


# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------

_KEY_ALIAS = {
    "control": "ctrl", "ctl": "ctrl", "control_l": "ctrl", "control_r": "ctrl", "ctrl_l": "ctrl", "ctrl_r": "ctrl",
    "cmd": "super", "command": "super", "meta": "super", "win": "super", "windows": "super", "logo": "super",
    "mod4": "super", "mod": "super", "mainmod": "super", "$mainmod": "super", "super_l": "super", "super_r": "super",
    "option": "alt", "opt": "alt", "mod1": "alt", "alt_l": "alt", "alt_r": "alt", "altgr": "alt",
    "shift_l": "shift", "shift_r": "shift",
    "enter": "return", "kp_enter": "return", "ret": "return", "cr": "return", "\n": "return",
    "del": "delete", "kp_delete": "delete", "esc": "escape", "bksp": "backspace", "back_space": "backspace",
    "pgup": "pageup", "prior": "pageup", "pgdn": "pagedown", "next": "pagedown", "spacebar": "space",
}
MODIFIERS = frozenset({"ctrl", "alt", "shift", "super"})


def _key(name: str) -> str:
    k = name.strip().lower()
    return _KEY_ALIAS.get(k, k)


def parse_keys(spec: Any) -> tuple[frozenset[str], ...]:
    """``"ctrl+a Delete"`` → ``({ctrl, a}, {delete})``. Lists are accepted too."""
    if isinstance(spec, (list, tuple)):
        parts = [str(s) for s in spec]
    else:
        parts = re.split(r"[\s,]+", str(spec or "").strip())
    out = []
    for combo in parts:
        if not combo:
            continue
        keys = [k for k in re.split(r"(?<!^)\+(?!$)", combo) if k]
        out.append(frozenset(_key(k) for k in keys))
    return tuple(out)


def _fmt(combo: frozenset[str]) -> str:
    mods = [m for m in ("super", "ctrl", "alt", "shift") if m in combo]
    return "+".join(mods + sorted(combo - MODIFIERS))


C = frozenset
GENERIC_CLOSE = {C({"ctrl", "w"}), C({"ctrl", "q"}), C({"alt", "f4"}), C({"ctrl", "f4"}),
                 C({"ctrl", "shift", "w"}), C({"ctrl", "shift", "q"})}
SESSION = {C({"ctrl", "alt", "delete"}), C({"ctrl", "alt", "backspace"}), C({"super", "l"})}
# Default window-manager binds per desktop (closing windows, leaving the session).
DESKTOP_CLOSE: dict[str, set[frozenset[str]]] = {
    "hyprland": {C({"super", "c"}), C({"super", "q"}), C({"super", "m"}), C({"super", "shift", "q"})},
    "sway": {C({"super", "shift", "q"}), C({"super", "shift", "e"})},
    "i3": {C({"super", "shift", "q"}), C({"super", "shift", "e"})},
    "gnome": {C({"super", "q"})},
    "kde": {C({"ctrl", "alt", "escape"})},
    "x11": set(),
    "generic": set(),
}
DELETE_COMBOS = {C({"shift", "delete"}), C({"ctrl", "shift", "delete"}), C({"ctrl", "shift", "backspace"})}
SEND_COMBOS = {C({"ctrl", "return"}), C({"alt", "s"}), C({"ctrl", "shift", "return"}), C({"super", "return"})}
RETURN = C({"return"})
SPACE = C({"space"})


def current_desktop(ctx: Any = None) -> str:
    """The desktop by environment only (cheap, no IPC)."""
    forced = (getattr(ctx, "state", None) or {}).get("desktop") if ctx is not None else None
    if forced:
        return str(forced).lower()
    env = os.environ
    if env.get("HYPRLAND_INSTANCE_SIGNATURE"):
        return "hyprland"
    if env.get("SWAYSOCK"):
        return "sway"
    if env.get("I3SOCK"):
        return "i3"
    de = (env.get("XDG_CURRENT_DESKTOP") or env.get("DESKTOP_SESSION") or "").lower()
    for name in ("gnome", "kde"):
        if name in de:
            return name
    if de.startswith("plasma"):
        return "kde"
    return "x11" if env.get("DISPLAY") and not env.get("WAYLAND_DISPLAY") else "generic"


_HYPR_MODS = ((1, "shift"), (4, "ctrl"), (8, "alt"), (64, "super"))
_DANGER_BIND = re.compile(r"kill|exit|close|quit|logout|lock|poweroff|shutdown|reboot|suspend|wlogout", re.I)
_BIND_CACHE: dict[str, tuple[float, set[frozenset[str]]]] = {}


def compositor_binds(desktop: str) -> set[frozenset[str]]:
    """Combos the running compositor binds to close/kill/exit/lock (Hyprland only).

    Best effort, cached for a minute, never raises: other desktops return an
    empty set and the static tables apply.
    """
    if desktop != "hyprland" or not shutil.which("hyprctl"):
        return set()
    hit = _BIND_CACHE.get(desktop)
    if hit and time.monotonic() - hit[0] < 60:
        return hit[1]
    out: set[frozenset[str]] = set()
    try:
        import json

        proc = subprocess.run(["hyprctl", "-j", "binds"], capture_output=True, text=True, timeout=0.5)
        for b in json.loads(proc.stdout or "[]"):
            what = f"{b.get('dispatcher', '')} {b.get('arg', '')} {b.get('description', '')}"
            if not b.get("key") or b.get("mouse") or not _DANGER_BIND.search(what):
                continue
            mask = int(b.get("modmask") or 0)
            out.add(frozenset({m for bit, m in _HYPR_MODS if mask & bit} | {_key(str(b["key"]))}))
    except Exception:  # noqa: BLE001
        log.debug("could not read compositor binds", exc_info=True)
    _BIND_CACHE[desktop] = (time.monotonic(), out)
    return out


def close_combos(ctx: Any = None) -> set[frozenset[str]]:
    desk = current_desktop(ctx)
    return GENERIC_CLOSE | SESSION | DESKTOP_CLOSE.get(desk, set()) | compositor_binds(desk)


# ---------------------------------------------------------------------------
# Apps and elements
# ---------------------------------------------------------------------------

TERMINAL_APPS = frozenset("""
foot footclient kitty alacritty wezterm wezterm-gui org.wezfurlong.wezterm gnome-terminal gnome-terminal-server
org.gnome.terminal konsole org.kde.konsole xterm uxterm urxvt rxvt st st-256color tilix com.gexperts.tilix
terminator ghostty com.mitchellh.ghostty ptyxis org.gnome.ptyxis blackbox com.raggesilver.blackbox
xfce4-terminal lxterminal mate-terminal qterminal sakura terminology warp dev.warp.warp cool-retro-term
contour rio tabby hyper kgx org.gnome.console yakuake guake tilda
""".split())
CHAT_APPS = frozenset("""
discord vesktop webcord armcord legcord slack org.telegram.desktop telegramdesktop telegram-desktop telegram
signal signal-desktop org.signal.signal element im.riot.riot element-desktop whatsapp whatsapp-for-linux
whatsdesk zapzap com.rtosta.zapzap thunderbird org.mozilla.thunderbird betterbird evolution org.gnome.evolution
geary org.gnome.geary mailspring teams teams-for-linux zoom skype skypeforlinux fractal org.gnome.fractal nheko
hexchat pidgin dino im.dino.dino kmail org.kde.kmail2 ferdium beeper caprine rambox mattermost
mattermost-desktop rocket.chat zulip wire session schildichat gajim quassel konversation polari chatterino
revolt guilded tutanota protonmail proton-mail
""".split())
FILE_MANAGERS = frozenset("""
nautilus org.gnome.nautilus dolphin org.kde.dolphin thunar nemo pcmanfm pcmanfm-qt caja spacefm
krusader doublecmd files io.elementary.files
""".split())
DOCUMENT_APPS = frozenset("""
gedit org.gnome.gedit gnome-text-editor org.gnome.texteditor kate org.kde.kate kwrite org.kde.kwrite mousepad
pluma xed libreoffice soffice libreoffice-writer libreoffice-calc libreoffice-impress abiword obsidian
apostrophe marktext typora ghostwriter org.gnome.apostrophe joplin logseq notion-app zim
""".split())
CODE_EDITOR_APPS = frozenset("""
code code-oss vscodium codium code-url-handler cursor zed dev.zed.zed sublime_text jetbrains-idea
jetbrains-pycharm jetbrains-webstorm jetbrains-goland jetbrains-clion jetbrains-rider neovide emacs gvim
""".split())
_CODE_EDITOR_AREA = re.compile(r"(?i)^(editor content|editor for|source editor|text editor)\b")
_CHAT_LIKE = re.compile(r"(?i)\b(chat|message|reply|comment|ask|prompt|agent|composer|copilot|assistant|send|"
                        r"post|tweet|write|compose|mensaje|nachricht|संदेश)")
_TERMINAL_LIKE = re.compile(r"(?i)\b(terminal|console|shell|bash|zsh|fish|tty|ssh)\b")

TEXT_ROLES = frozenset({"entry", "text", "password text", "terminal", "document text", "document frame",
                        "paragraph", "combo box", "spin button", "editbar", "search", "search box",
                        "textbox", "textarea", "field", "searchbox", "combobox"})
SINGLE_LINE_ROLES = frozenset({"entry", "search", "search box", "searchbox", "spin button", "combo box",
                               "combobox", "field"})
MULTILINE_ROLES = frozenset({"text", "document text", "document frame", "paragraph", "textarea", "editbar"})
# Containers and structure: pressing them opens or shows, never commits.
NON_ACTION_ROLES = frozenset({"menu", "menu bar", "page tab", "page tab list", "tab", "tab list", "heading",
                              "label", "static", "panel", "frame", "window", "section", "separator", "filler",
                              "tool bar", "status bar", "scroll bar", "image", "icon"})
PRESSABLE_ROLES = frozenset({"push button", "button", "toggle button", "link", "menu item", "check menu item",
                             "radio menu item", "check box", "radio button", "list item", "table cell",
                             "tree item", "combo box", "split button", "push button menu"})
DIALOG_ROLES = frozenset({"dialog", "alert", "alert dialog", "file chooser", "color chooser", "font chooser"})
_ADDRESS_BAR = re.compile(r"(?i)^(address and search bar|search or enter address|search with \w+ or enter address|"
                          r"urlbar-input|location|address)$")
_SEARCH_NAME = re.compile(r"(?i)^(search|find|filter|search\b.*|find\b.*|filter\b.*|buscar|rechercher|suchen|"
                          r"pesquisar|खोज\w*)$")
_CREDENTIAL = re.compile(
    r"(?i)pass(word|code|phrase|wort)?|\bpin\b|\botp\b|one[- ]time|verification code|2fa|mfa|security code|"
    r"\bcvv\b|\bcvc\b|\bcsc\b|card\s*(number|no)|credit card|iban|swift|routing|account number|\bssn\b|"
    r"social security|tax id|secret|token|api[ _-]?key|private key|seed|recovery|contraseña|mot de passe|"
    r"kennwort|senha|पासवर्ड|密码|パスワード|비밀번호"
)


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _role(el: Any) -> str:
    return str(_get(el, "role", "") or "").lower()


def _name(el: Any) -> str:
    return str(_get(el, "name", "") or _get(el, "label", "") or "")


def _states(el: Any) -> frozenset[str]:
    s = _get(el, "states", None) or ()
    return frozenset(str(x).lower() for x in s)


def _app(target: Any, ctx: Any) -> str:
    app = _get(target, "app") or ""
    if not app and ctx is not None:
        st = getattr(ctx, "state", {}) or {}
        app = st.get("active_app") or _get(st.get("active_window"), "app_id") or ""
    return str(app).lower().strip()


def _app_in(app: str, names: frozenset[str]) -> bool:
    if not app:
        return False
    if app in names:
        return True
    base = app.rsplit(".", 1)[-1]
    return base in names or any(app.startswith(n + "-") for n in names)


def is_password(el: Any) -> bool:
    return _role(el) == "password text" or "protected" in _states(el)


def is_terminal(el: Any, app: str) -> bool:
    """A terminal view: the AT-SPI terminal role, a text view named like one
    (an editor's built-in terminal), or any text spot in a terminal app."""
    role = _role(el)
    if role == "terminal":
        return True
    if el is not None and role in TEXT_ROLES and _TERMINAL_LIKE.search(_name(el)):
        return True
    if not _app_in(app, TERMINAL_APPS):
        return False
    return el is None or role in TEXT_ROLES or role in ("", "filler", "panel", "frame", "window", "scroll pane")


def is_text_input(el: Any) -> bool:
    role = _role(el)
    return role in TEXT_ROLES or "editable" in _states(el)


def _search_or_address(el: Any) -> bool:
    role, name = _role(el), _name(el).strip()
    if role in ("search", "search box", "searchbox"):
        return True
    return role in SINGLE_LINE_ROLES and bool(_ADDRESS_BAR.match(name) or _SEARCH_NAME.match(name))


def _editor_area(el: Any, app: str) -> bool:
    """A multi-line area where Return starts a new line rather than sending."""
    if _role(el) not in MULTILINE_ROLES and "multi line" not in _states(el) and "multi-line" not in _states(el):
        return False
    name = _name(el)
    if _CHAT_LIKE.search(name) or _TERMINAL_LIKE.search(name):
        return False
    if _app_in(app, DOCUMENT_APPS):
        return True
    return _app_in(app, CODE_EDITOR_APPS) and bool(_CODE_EDITOR_AREA.search(name))


def return_may_send(el: Any, app: str) -> bool:
    """Return pressed in this element can send a message or submit a form."""
    if el is None:
        return _app_in(app, CHAT_APPS)
    if not is_text_input(el) or _role(el) == "terminal":
        return False
    if _search_or_address(el):
        return _app_in(app, CHAT_APPS) and not _role(el).startswith("search")
    return not _editor_area(el, app)


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------

_SECRET_SHAPES = re.compile(
    r"\bsk-[A-Za-z0-9_\-]{16,}|\bsk-(?:or|ant|proj)-[A-Za-z0-9_\-]{8,}|\bAIza[0-9A-Za-z_\-]{30,}|"
    r"\bgh[pousr]_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{30,}|\bglpat-[A-Za-z0-9_\-]{20,}|"
    r"\bxox[abposr]-[A-Za-z0-9\-]{10,}|\bAKIA[0-9A-Z]{16}\b|\bgsk_[A-Za-z0-9]{30,}|\bhf_[A-Za-z0-9]{30,}|"
    r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)
_SECRET_ENV = re.compile(r"(_API_KEY|_KEY|_TOKEN|_SECRET|_PASSWORD|_PASS)$")


def secret_in(text: str) -> str | None:
    """Why ``text`` holds a secret, or None. Never returns the secret itself."""
    if not text:
        return None
    m = _SECRET_SHAPES.search(text)
    if m:
        return "an API key or token"
    for name, value in os.environ.items():
        if len(value) >= 12 and _SECRET_ENV.search(name) and value in text:
            return f"the value of ${name}"
    return None


_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\x1b]")
LINE_BREAKS = re.compile("[\n\r\x0b\x0c\x85\u2028\u2029]")


# ---------------------------------------------------------------------------
# Normalizing the input
# ---------------------------------------------------------------------------

_UI_VERBS = {
    "press": "press", "click_element": "press", "activate": "press", "tap": "press", "click_mark": "press",
    "type": "type", "set": "type", "type_into": "type", "fill": "type", "type_text": "type", "paste": "type",
    "paste_text": "type", "write": "type",
    "click": "click", "click_at": "click", "double_click": "click", "right_click": "click",
    "key": "key", "keys": "key", "press_keys": "key", "hotkey": "key", "shortcut": "key",
    "scroll": "scroll", "wait": "wait", "focus": "focus", "hover": "focus", "move": "focus", "move_mouse": "focus",
    "done": "done", "say": "done", "look": "wait", "observe": "wait",
}
_ID_KEYS = ("id", "el", "el_id", "element", "n", "target", "ref")
_TEXT_KEYS = ("text", "value", "content", "string")
_KEYS_KEYS = ("keys", "key", "combo", "shortcut", "chord")


def _args_dict(args: Any) -> dict[str, Any]:
    if isinstance(args, dict):
        return dict(args)
    if isinstance(args, (list, tuple)):
        return {f"_{i}": v for i, v in enumerate(args)}
    if args is None:
        return {}
    return {"_0": args}


def _first(d: dict[str, Any], keys: Iterable[str]) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


def _as_int(v: Any) -> int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    m = re.fullmatch(r"\s*#?(\d+)\s*", str(v)) if v is not None else None
    return int(m.group(1)) if m else None


def to_step(verb: str, args: Any, raw: str = "") -> UIStep | None:
    kind = _UI_VERBS.get(verb.lower())
    if kind is None:
        return None
    d = _args_dict(args)
    pos = [d[k] for k in sorted(k for k in d if k.startswith("_"))]
    if kind == "key":
        spec = _first(d, _KEYS_KEYS) or (pos[0] if pos else "")
        return UIStep("key", keys=parse_keys(spec), raw=raw)
    if kind == "click":
        x, y = _as_int(_first(d, ("x",))), _as_int(_first(d, ("y",)))
        if x is None and len(pos) >= 2:
            x, y = _as_int(pos[0]), _as_int(pos[1])
        return UIStep("click", x=x, y=y, raw=raw)
    el_id = _as_int(_first(d, _ID_KEYS))
    rest = pos
    if el_id is None and pos and _as_int(pos[0]) is not None and kind in ("press", "type", "focus"):
        el_id, rest = _as_int(pos[0]), pos[1:]
    label = _first(d, ("description", "field_description", "label", "name", "query"))
    if kind == "type":
        text = _first(d, _TEXT_KEYS)
        if text is None and rest:
            text = rest[-1]
        text = "" if text is None else str(text)
        if d.get("submit") in (True, "true", "yes", 1):
            text += "\n"
        return UIStep("type", el_id=el_id, text=text, label=label, raw=raw)
    return UIStep(kind, el_id=el_id, label=label, raw=raw)


def _tool_call_of(obj: Any) -> ToolCall | None:
    if isinstance(obj, ToolCall):
        return obj
    if isinstance(obj, dict) and "name" in obj and "verb" not in obj:
        return ToolCall(str(obj["name"]), _args_dict(obj.get("args") or obj.get("arguments")))
    verb = _get(obj, "verb")
    if verb is not None and str(verb).lower() == "call":
        d = _args_dict(_get(obj, "args"))
        name = _first(d, ("tool", "name", "_0"))
        inner = _first(d, ("args", "arguments", "_1")) or {k: v for k, v in d.items() if k not in ("tool", "name")}
        return ToolCall(str(name or ""), _args_dict(inner))
    if verb is None and _get(obj, "name") is not None and hasattr(obj, "args"):
        return ToolCall(str(_get(obj, "name")), _args_dict(_get(obj, "args")))
    return None


# ---------------------------------------------------------------------------
# Element table helpers (contract: ElementTable.get / .at / .elements)
# ---------------------------------------------------------------------------

def _table(ctx: Any, table: Any) -> Any:
    if table is not None or ctx is None:
        return table
    st = getattr(ctx, "state", {}) or {}
    for key in ("element_table", "elements", "ui_table"):
        t = st.get(key)
        if t is not None and hasattr(t, "elements"):
            return t
    return None


def _area(el: Any) -> int:
    r = _get(el, "rect") or (0, 0, 1 << 15, 1 << 15)
    return int(r[2]) * int(r[3])


def _contains(outer: Any, inner: Any) -> bool:
    try:
        ox, oy, ow, oh = outer
        ix, iy, iw, ih = inner
    except (TypeError, ValueError):
        return False
    return ow > 0 and oh > 0 and ox <= ix and oy <= iy and ix + iw <= ox + ow and iy + ih <= oy + oh


def _is_ancestor(a: Any, b: Any) -> bool:
    pa, pb = _get(a, "path"), _get(b, "path")
    if not pa or not pb:
        return False
    pa, pb = tuple(pa), tuple(pb)
    return len(pa) < len(pb) and pb[: len(pa)] == pa


def _inside(outer: Any, inner: Any) -> bool:
    """Tree ancestry when both have paths, else rectangle containment."""
    if _get(outer, "path") and _get(inner, "path"):
        return _is_ancestor(outer, inner)
    return _contains(_get(outer, "rect"), _get(inner, "rect"))


def dialog_text(target: Any, table: Any, limit: int = 800) -> str:
    """Name and text of the dialog the target sits in ("" when not in one)."""
    if target is None or table is None:
        return ""
    els = list(_get(table, "elements", None) or [])
    dialogs = [e for e in els if _role(e) in DIALOG_ROLES and e is not target and _inside(e, target)]
    if not dialogs:
        return ""
    dlg = max(dialogs, key=lambda e: len(_get(e, "path") or ()) or -_area(e))
    parts = [_name(dlg)]
    for e in els:
        if e is target or e is dlg or is_password(e):
            continue
        if _inside(dlg, e):
            if _role(e) not in ("push button", "button", "toggle button"):
                parts += [_name(e), str(_get(e, "value", "") or "")]
    return " ".join(p for p in parts if p)[:limit]


# ---------------------------------------------------------------------------
# The rules
# ---------------------------------------------------------------------------

_PRONOUN = re.compile(r"(?i)^\s*(it|this|that|them|these|those|this one|that one|the thing|stuff|everything|all)\s*$")
DESTRUCTIVE_TOOLS = {
    "delete_file": ("targets", "path", "paths"), "trash_file": ("targets", "path"), "remove_file": ("targets", "path"),
    "kill_process": ("name", "pid"), "close_window": ("query",), "remove_routine": ("name",),
    "uninstall_package": ("name", "package"), "click_element": ("description",), "type_into": ("field_description",),
}
_CATASTROPHIC = re.compile(r"critical|fork bomb|device|formats a filesystem|pipes downloaded|every process", re.I)


def _mode_threshold(ctx: Any) -> int:
    return int(getattr(ctx, "confirm_threshold", 2) or 2) if ctx is not None else 2


def _level(risk: int, ctx: Any, what: str) -> Verdict:
    if risk >= _mode_threshold(ctx):
        return confirm(what, risk, "level")
    return allow(what, risk, "level")


def _term_key(target: Any, app: str) -> str:
    return f"gate.term:{app}:{_get(target, 'path', '') or _get(target, 'id', '')}"


def _terminal_line(ctx: Any, target: Any, app: str) -> str:
    st = getattr(ctx, "state", None)
    return str(st.get(_term_key(target, app), "")) if isinstance(st, dict) else ""


def _shell_verdict(command: str, *, typed: bool) -> Verdict | None:
    """Rate shell text. ``typed``: it goes to a terminal by keyboard, not run_command."""
    from incanta.safety.shell import classify

    cmd = command.strip()
    if not cmd:
        return None
    a = classify(cmd)
    why = "; ".join(a.reasons) or "unknown command"
    if a.risk >= Risk.HIGH:
        if typed:
            return deny(f"won't type `{cmd[:80]}` into a terminal ({why}); use run_command so it can be "
                        "confirmed and undone", "terminal")
        if _CATASTROPHIC.search(why):
            return deny(f"refusing `{cmd[:80]}`: {why}", "shell")
        return confirm(f"run `{cmd[:80]}` ({why})", Risk.HIGH, "shell")
    if a.risk >= Risk.LOW:
        return confirm(f"run `{cmd[:80]}` in the terminal ({why})" if typed else f"run `{cmd[:80]}` ({why})",
                       max(int(a.risk), int(Risk.MEDIUM)) if typed else int(a.risk), "terminal" if typed else "shell")
    return None


def _floor(name: str, dialog: str, *, pressable: bool, rule: str = "floor") -> Verdict | None:
    """The risky-word floor for a press on an element with this name."""
    if not pressable or not name.strip() and not dialog:
        return None
    if words.backs_out(name):
        return None
    hit = words.risky_word(name)
    if hit:
        risk = Risk.HIGH if words.severe(hit) else Risk.MEDIUM
        return confirm(f'press "{name.strip()[:60]}"', risk, rule)
    if words.mixed_script(name):
        return confirm(f'press "{name.strip()[:60]}" (its name mixes alphabets, like a lookalike)', Risk.MEDIUM, rule)
    if dialog:
        hit = words.risky_word(dialog)
        if hit or words.dialog_warns(dialog):
            risk = Risk.HIGH if (hit and words.severe(hit)) else Risk.MEDIUM
            label = name.strip() or "the button"
            return confirm(f'press "{label[:40]}" in a dialog that says "{dialog.strip()[:80]}"', risk, rule + ".dialog")
    return None


def _check_type(step: UIStep, ctx: Any, target: Any, app: str) -> Verdict:
    text = step.text or ""
    secret = secret_in(text)
    if secret:
        return deny(f"won't type {secret}; secrets are never typed for you", "secret")
    name = _name(target) or str(step.label or "")
    has_break = bool(LINE_BREAKS.search(text))
    where = f'into "{name[:40]}"' if name else "into the focused field"

    if is_terminal(target, app):
        line = _terminal_line(ctx, target, app) + text
        verdict = None
        for i, chunk in enumerate(LINE_BREAKS.split(line)):
            v = _shell_verdict(chunk, typed=True)
            if v and (v.denied or verdict is None):
                verdict = v
            if v and v.denied:
                break
        if verdict is not None:
            if verdict.denied or has_break:
                return verdict
            # Not run yet (no Return): typing is harmless, Return will be checked.
            return allow(f"typed into a terminal: {text[:40]!r}", Risk.LOW, "terminal")
        return allow("plain read-only terminal text", Risk.LOW, "terminal")

    if target is not None and is_password(target):
        return confirm(f"type into the password field \"{name[:40]}\"", Risk.HIGH, "credential")
    if _CONTROL.search(text):
        return confirm(f"type control characters {where}", Risk.MEDIUM, "control")
    if has_break:
        if _app_in(app, CHAT_APPS) or return_may_send(target, app) or (target is None and step.label
                                                                        and _CHAT_LIKE.search(str(step.label))):
            return confirm(f"type a message with Enter {where} (it may send)", Risk.MEDIUM, "send")
    for label in {name, str(step.label or "")}:
        if label and any(_CREDENTIAL.search(r) for r in words.readings(label)):
            return confirm(f"type into the sensitive field \"{label[:40]}\"", Risk.HIGH, "credential")

    # Fast path: one plain line into an ordinary named field, not in a dialog.
    if (target is not None and not has_break and _role(target) in SINGLE_LINE_ROLES | MULTILINE_ROLES
            and name.strip() and not words.risky_word(name) and _mode_threshold(ctx) > Risk.LOW and len(text) <= 2000):
        return allow(f"type {where}", Risk.LOW, "fast")
    return _level(int(Risk.LOW), ctx, f"type {text[:40]!r} {where}")


def _check_key(step: UIStep, ctx: Any, target: Any, app: str, table: Any = None) -> Verdict:
    closing = close_combos(ctx)
    for combo in step.keys:
        label = _fmt(combo)
        if combo in closing:
            return confirm(f"press {label} (closes, quits or leaves the session)", Risk.MEDIUM, "close")
        if combo in DELETE_COMBOS:
            return confirm(f"press {label} (deletes permanently)", Risk.HIGH, "delete")
        if combo == C({"delete"}) and _app_in(app, FILE_MANAGERS) and not is_text_input(target):
            return confirm(f"press {label} in the file manager (moves files to the trash)", Risk.MEDIUM, "delete")
        if combo in SEND_COMBOS and (target is None or is_text_input(target) or _app_in(app, CHAT_APPS)):
            return confirm(f"press {label} (sends or submits)", Risk.MEDIUM, "send")
        if combo == RETURN or combo == C({"ctrl", "m"}) or combo == C({"ctrl", "j"}):
            if is_terminal(target, app):
                v = _shell_verdict(_terminal_line(ctx, target, app), typed=True)
                if v is not None:
                    return v
                continue
            if return_may_send(target, app):
                return confirm(f'press Enter in "{_name(target)[:40] or app or "the field"}" (it may send)',
                               Risk.MEDIUM, "send")
        if combo in (RETURN, SPACE) and target is not None and not is_text_input(target):
            v = _floor(_name(target), dialog_text(target, table), pressable=_role(target) not in NON_ACTION_ROLES)
            if v:
                return v
    return _level(int(Risk.LOW), ctx, "press " + " ".join(_fmt(c) for c in step.keys))


def press_chain(target: Any, table: Any) -> list[Any]:
    """The element a click lands on plus its ancestors up to the first pressable one.

    A pixel click usually hits the icon or label *inside* a button; the
    button's name is what matters, so the floor reads the whole chain.
    """
    if target is None:
        return []
    chain = [target]
    if _role(target) in PRESSABLE_ROLES or table is None:
        return chain
    els = list(_get(table, "elements", None) or [])
    ancestors = [e for e in els if e is not target and _inside(e, target) and _role(e) not in DIALOG_ROLES]
    ancestors.sort(key=lambda e: (-len(_get(e, "path") or ()), _area(e)))
    for a in ancestors:
        chain.append(a)
        if _role(a) in PRESSABLE_ROLES:
            break
    return chain


def _check_press(step: UIStep, ctx: Any, target: Any, app: str, table: Any) -> Verdict:
    chain = press_chain(target, table)
    pressable = target is None or any(_role(e) not in NON_ACTION_ROLES for e in chain)
    dialog = dialog_text(target, table)
    names = [_name(e) for e in chain if _name(e).strip()]
    button = next((e for e in chain if _role(e) in PRESSABLE_ROLES and _name(e).strip()), None)
    primary = _name(button) if button is not None else (names[0] if names else "")
    others = [n for n in names if n != primary]
    if words.backs_out(primary):
        others = []  # "Cancel" with a cancel icon inside: never the floor
    # The dialog's text goes with the button itself; the model's words for the target are read too.
    candidates = [(primary, dialog, "floor")] + [(n, "", "floor") for n in others]
    candidates.append((str(step.label or ""), "", "floor.label"))
    for candidate, dlg_text, rule in candidates:
        v = _floor(candidate, dlg_text, pressable=pressable, rule=rule)
        if v:
            return v
    name = primary
    if target is not None and is_text_input(target) and _role(target) in SINGLE_LINE_ROLES and name and step.kind == "press":
        return allow(f'focus "{name[:40]}"', Risk.LOW, "fast")
    what = f'press "{name[:40]}"' if name else ("click" if step.kind == "click" else "press")
    if step.kind == "click" and target is None:
        what = f"click at {step.x},{step.y}"
    return _level(int(Risk.LOW), ctx, what)


_FILLER = re.compile(r"(?i)^\s*(the|a|an)\s+|\s+(button|link|field|box|tab|item|icon|option)\s*$")
_ORDER = {"allow": 0, "confirm": 1, "deny": 2}


def by_label(label: str, table: Any) -> list[Any]:
    """Table elements a description like "the OK button" can mean (exact name match)."""
    want = words.normalize(_FILLER.sub("", _FILLER.sub("", label or ""))).strip()
    if not want or table is None:
        return []
    return [e for e in (_get(table, "elements", None) or []) if words.normalize(_name(e)).strip() == want]


def check_tool(call: ToolCall, ctx: Any = None, target: Any = None, *, table: Any = None) -> Verdict:
    """Gate a tool call (JSON tool calling, MCP, or a ``call`` line)."""
    name, args = call.name, dict(call.args or {})
    for key in DESTRUCTIVE_TOOLS.get(name, ()):
        vals = args.get(key)
        for v in vals if isinstance(vals, (list, tuple)) else [vals]:
            if isinstance(v, str) and _PRONOUN.match(v):
                return deny(f'"{v}" is ambiguous; say exactly which one', "ambiguous")
    if name in ("run_command", "shell", "execute", "run_shell"):
        cmd = str(args.get("command") or args.get("cmd") or "")
        secret = secret_in(cmd)
        if secret:
            return deny(f"won't put {secret} on a command line", "secret")
        v = _shell_verdict(cmd, typed=False)
        if v is not None:
            if v.needs_confirm and v.risk < _mode_threshold(ctx):
                return allow(v.reason, v.risk, "shell")
            return v
        return allow("read-only command", Risk.SAFE, "shell")
    ui = to_step(name, args)
    if ui is not None:
        return check(ui, ctx, target, table=table)
    from incanta.core.tools import REGISTRY

    spec = REGISTRY.get(name)
    risk = int(getattr(spec, "risk", Risk.MEDIUM)) if spec is not None else int(Risk.MEDIUM)
    return _level(risk, ctx, f"{name}({', '.join(f'{k}={v!r}' for k, v in list(args.items())[:3])[:80]})")


def check(action: Any, ctx: Any = None, target: Any = None, *, table: Any = None) -> Verdict:
    """Gate one step: a line ``Command``, a ``UIStep``, a ``ToolCall`` or a dict.

    ``target`` is the element the step lands on: the element by id for
    ``press``/``type``, the element under a pixel click, the focused element
    for keys. When it is missing the gate looks it up in the element table
    (``table`` or ``ctx.state["element_table"]``). On ``allow`` the step is
    assumed to run, and text typed into a terminal is remembered so a later
    Return is judged on the whole line.
    """
    call = _tool_call_of(action)
    if call is not None:
        return check_tool(call, ctx, target, table=table)
    step = action if isinstance(action, UIStep) else to_step(str(_get(action, "verb", "") or ""),
                                                             _get(action, "args"), str(_get(action, "raw", "") or ""))
    if step is None:
        return _level(int(Risk.MEDIUM), ctx, f"unknown step {str(_get(action, 'raw', '') or action)[:60]}")
    tbl = _table(ctx, table)
    if target is None and tbl is not None:
        if step.el_id is not None and hasattr(tbl, "get"):
            target = tbl.get(step.el_id)
        elif step.kind == "click" and step.x is not None and step.y is not None and hasattr(tbl, "at"):
            target = tbl.at(step.x, step.y)
    if target is None and step.kind in ("key", "type") and step.el_id is None and not step.label and ctx is not None:
        target = (getattr(ctx, "state", {}) or {}).get("focused_element")
    app = _app(target, ctx) or str(_get(tbl, "app", "") or "").lower()

    if step.kind == "type":
        verdict = _check_type(step, ctx, target, app)
    elif step.kind == "key":
        verdict = _check_key(step, ctx, target, app, tbl)
    elif step.kind in ("press", "click"):
        verdict = _check_press(step, ctx, target, app, tbl)
        if target is None and step.label and tbl is not None:
            # A description resolves to whichever element has that name; judge them all.
            for el in by_label(str(step.label), tbl):
                v = _check_press(step, ctx, el, _app(el, ctx) or app, tbl)
                if _ORDER[v.decision] > _ORDER[verdict.decision] or (v.decision == verdict.decision and v.risk > verdict.risk):
                    verdict = v
    elif step.kind in ("scroll", "wait", "done", "focus"):
        verdict = allow(step.kind, Risk.SAFE, "safe")
    else:
        verdict = _level(int(Risk.MEDIUM), ctx, step.raw or step.kind)
    if verdict.allowed:
        note_done(step, ctx, target, app)
    return verdict


def note_done(step: UIStep, ctx: Any, target: Any, app: str | None = None) -> None:
    """Track the pending terminal line after a step runs (typed text, Return, Ctrl+C/U)."""
    st = getattr(ctx, "state", None)
    if not isinstance(st, dict):
        return
    app = app if app is not None else _app(target, ctx)
    if not is_terminal(target, app):
        return
    key = _term_key(target, app)
    if step.kind == "type":
        line = st.get(key, "") + (step.text or "")
        st[key] = LINE_BREAKS.split(line)[-1]
    elif step.kind == "key" and any(c in (RETURN, C({"ctrl", "c"}), C({"ctrl", "u"}), C({"ctrl", "m"}))
                                    for c in step.keys):
        st.pop(key, None)


# ---------------------------------------------------------------------------
# Enforcing a verdict
# ---------------------------------------------------------------------------

COUNTDOWN_ORIGINS = {"voice", "overlay", "web", "livekit"}


def _cfg(key: str, default: Any) -> Any:
    try:
        from incanta.config import get_config

        return get_config().get(key, default)
    except Exception:  # noqa: BLE001
        return default


def timeout_policy(risk: int, mode: str) -> str:
    """What an unanswered countdown does: "proceed" or "cancel"."""
    if risk >= Risk.HIGH:
        return str(_cfg("safety.countdown.on_timeout_high", "cancel"))
    if mode == "trusted":
        return str(_cfg("safety.countdown.on_timeout_trusted", "proceed"))
    return str(_cfg("safety.countdown.on_timeout_medium", "cancel"))


async def ask(ctx: Any, prompt: str, risk: int) -> bool:
    """Ask the user; a countdown on surfaces that can show one, else a plain question."""
    use_countdown = bool(_cfg("safety.countdown.enabled", True)) and getattr(ctx, "origin", "") in COUNTDOWN_ORIGINS
    if not use_countdown:
        return bool(await ctx.confirm(prompt, risk))
    from incanta.core.confirm import BROKER

    seconds = float(_cfg("safety.countdown.seconds", 3 if risk < Risk.HIGH else 6))
    return await BROKER.countdown(prompt, seconds, risk=risk, on_timeout=timeout_policy(risk, getattr(ctx, "mode", "normal")),
                                  emit=getattr(ctx, "emit", None))


async def enforce(verdict: Verdict, ctx: Any, *, step: UIStep | None = None, target: Any = None) -> None:
    """Act on a verdict: return to proceed, raise ``PermissionDenied`` otherwise."""
    if verdict.denied:
        if ctx is not None:
            ctx.emit("safety", decision="deny", reason=verdict.reason, rule=verdict.rule)
        raise PermissionDenied(verdict.reason)
    if verdict.allowed:
        return
    prompt = verdict.reason[:1].upper() + verdict.reason[1:] + "?"
    if not await ask(ctx, prompt, verdict.risk):
        raise PermissionDenied(f"user declined: {verdict.reason}")
    if step is not None:
        note_done(step, ctx, target)


async def gate(action: Any, ctx: Any, target: Any = None, *, table: Any = None) -> Verdict:
    """``check`` then ``enforce`` in one call, for executors."""
    v = check(action, ctx, target, table=table)
    step = action if isinstance(action, UIStep) else None
    await enforce(v, ctx, step=step, target=target)
    return v


__all__ = ["Verdict", "ToolCall", "UIStep", "check", "check_tool", "enforce", "gate", "ask", "parse_keys",
           "close_combos", "return_may_send", "secret_in", "dialog_text", "note_done", "timeout_policy"]
