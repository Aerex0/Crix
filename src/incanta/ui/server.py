"""Incanta web dashboard, phone remote and event fan-out.

Runtimes embed it::

    runner = await incanta.ui.server.start(submit, interrupt)   # http://127.0.0.1:7777

``incanta serve`` runs it standalone with its own text-only ``IncantaAgent``.

Endpoints
  GET  /                 dashboard SPA (ui/static/index.html, no CDN)
  WS   /ws               every BUS event as JSON; accepts {"type":"say","text"},
                         {"type":"confirm","approved","id"?}, {"type":"interrupt"}
  GET  /events           the same stream as Server-Sent Events (used by the overlay)
  GET  /api/state        current state, pending confirm, recent events
  GET  /api/tools        the tool registry
  GET  /api/audit        tail of audit.jsonl (?limit=100)
  POST /api/say          {"text"}           (overlay / scripts)
  POST /api/confirm      {"approved": bool, "id"?, "how"?}  answers BROKER (a countdown by id)
  POST /api/interrupt
  POST /api/audio        raw audio body (webm/ogg/wav) -> STT -> submit

Remote access (``--lan``) binds 0.0.0.0 and requires a random token, passed as
``?token=`` (stored in a cookie by the page), an ``X-Incanta-Token`` header or a
``Authorization: Bearer`` header. Browsers only allow the microphone on secure
origins: http://localhost works, http://192.168.x.y does not, so over the LAN
the phone gets text input unless you put Incanta behind HTTPS (e.g. ``tailscale
serve`` or a reverse proxy). Hold-to-talk is shown only when the mic is usable.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import hmac
import json
import logging
import secrets
import shutil
import socket
import subprocess
import sys
import time
import wave
import io
from pathlib import Path
from typing import Any, Awaitable, Callable

from aiohttp import WSMsgType, web

from incanta.core.events import BUS, Event

log = logging.getLogger("incanta.ui.server")

STATIC_DIR = Path(__file__).parent / "static"
SubmitFn = Callable[[str], Awaitable[None]]
InterruptFn = Callable[[], Any]

K_SUBMIT = web.AppKey("submit", object)
K_INTERRUPT = web.AppKey("interrupt", object)
K_TOKEN = web.AppKey("token", object)
K_TRACKER = web.AppKey("tracker", object)
K_TASKS = web.AppKey("tasks", set)
K_SOCKETS = web.AppKey("sockets", set)

MAX_AUDIO_BYTES = 20 * 1024 * 1024


# ---------------------------------------------------------------------------
# State tracking
# ---------------------------------------------------------------------------


class StateTracker:
    """Remembers what the UI needs on (re)connect: current state, pending confirm, recent events."""

    def __init__(self, history: int = 200) -> None:
        self.state = "idle"
        self.since = time.time()
        self.pending_confirm: dict[str, Any] | None = None
        self.last_transcript = ""
        self.last_reply = ""
        self.recent: collections.deque[dict[str, Any]] = collections.deque(maxlen=history)
        self._unsub: Callable[[], None] | None = None

    def attach(self, bus: Any = BUS) -> None:
        self._unsub = bus.subscribe(self.on_event)

    def detach(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None

    def on_event(self, ev: Event) -> None:
        d = ev.to_dict()
        self.recent.append(_jsonable(d))
        if ev.kind == "state":
            self.state = str(ev.data.get("state", "idle"))
            self.since = ev.ts
        elif ev.kind == "confirm":
            self.pending_confirm = _jsonable(d)
        elif ev.kind == "confirm_result":
            self.pending_confirm = None
        elif ev.kind == "transcript":
            self.last_transcript = str(ev.data.get("text", ""))
        elif ev.kind == "reply" and ev.data.get("final"):
            self.last_reply = str(ev.data.get("text", ""))

    def snapshot(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "since": self.since,
            "pending_confirm": self.pending_confirm,
            "last_transcript": self.last_transcript,
            "last_reply": self.last_reply,
            "recent": list(self.recent)[-80:],
        }


def _jsonable(obj: Any) -> Any:
    try:
        return json.loads(json.dumps(obj, default=str))
    except Exception:  # noqa: BLE001
        return {"kind": "error", "message": "unserializable event"}


def _event_json(ev: Event) -> str:
    return json.dumps(ev.to_dict(), default=str)


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


def _request_token(request: web.Request) -> str:
    tok = request.query.get("token") or request.headers.get("X-Incanta-Token") or request.cookies.get("incanta_token") or ""
    auth = request.headers.get("Authorization", "")
    if not tok and auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
    return tok


@web.middleware
async def _auth_mw(request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]) -> web.StreamResponse:
    token = request.app[K_TOKEN]
    if token and request.path not in ("/favicon.ico", "/manifest.json"):
        got = _request_token(request)
        if not got or not hmac.compare_digest(got, token):
            if request.path == "/":
                return web.Response(status=401, text="Incanta: open the link with ?token=... printed in the terminal.")
            return web.json_response({"error": "unauthorized"}, status=401)
    resp = await handler(request)
    if token and request.query.get("token") and isinstance(resp, web.Response):
        resp.set_cookie("incanta_token", token, httponly=True, samesite="Strict", max_age=30 * 86400)
    return resp


# ---------------------------------------------------------------------------
# Actions shared by WS and REST
# ---------------------------------------------------------------------------


def _spawn(app: web.Application, coro: Awaitable[Any]) -> asyncio.Task[Any]:
    task = asyncio.ensure_future(coro)
    tasks: set[asyncio.Task[Any]] = app[K_TASKS]
    tasks.add(task)

    def _done(t: asyncio.Task[Any]) -> None:
        tasks.discard(t)
        if not t.cancelled() and t.exception() is not None:
            log.error("submit failed: %s", t.exception())
            BUS.emit("error", message=f"{type(t.exception()).__name__}: {t.exception()}")
            BUS.emit("state", state="idle")

    task.add_done_callback(_done)
    return task


def _do_say(app: web.Application, text: str) -> bool:
    text = (text or "").strip()
    if not text:
        return False
    _spawn(app, app[K_SUBMIT](text[:4000]))
    return True


def _do_confirm(approved: bool, cid: Any = None, how: Any = None) -> bool:
    """Answer a pending question or countdown (``cid`` picks one; else the oldest)."""
    from incanta.core.confirm import BROKER

    return BROKER.answer(bool(approved), id=str(cid) if cid else None, how=str(how) if how else None)


async def _do_interrupt(app: web.Application) -> None:
    fn = app[K_INTERRUPT]
    if fn is None:
        return
    res = fn()
    if asyncio.iscoroutine(res):
        await res


async def _handle_message(app: web.Application, msg: dict[str, Any]) -> dict[str, Any]:
    kind = msg.get("type")
    if kind == "say":
        return {"type": "ack", "ok": _do_say(app, str(msg.get("text", "")))}
    if kind == "confirm":
        return {"type": "ack", "ok": _do_confirm(bool(msg.get("approved")), msg.get("id"), msg.get("how"))}
    if kind == "interrupt":
        await _do_interrupt(app)
        return {"type": "ack", "ok": True}
    if kind == "ping":
        return {"type": "pong", "ts": time.time()}
    return {"type": "ack", "ok": False, "error": f"unknown type {kind!r}"}


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


async def index(request: web.Request) -> web.StreamResponse:
    path = STATIC_DIR / "index.html"
    if not path.exists():
        return web.Response(text="Incanta dashboard missing (ui/static/index.html).", status=500)
    return web.Response(body=path.read_bytes(), content_type="text/html", headers={"Cache-Control": "no-cache"})


async def manifest(request: web.Request) -> web.Response:
    return web.json_response(
        {
            "name": "Incanta",
            "short_name": "Incanta",
            "start_url": "/",
            "display": "standalone",
            "background_color": "#07070c",
            "theme_color": "#07070c",
        }
    )


async def ws_handler(request: web.Request) -> web.StreamResponse:
    ws = web.WebSocketResponse(heartbeat=25)
    await ws.prepare(request)
    app = request.app
    app[K_SOCKETS].add(ws)
    q = BUS.queue()
    await ws.send_str(json.dumps({"kind": "hello", "ts": time.time(), **app[K_TRACKER].snapshot()}, default=str))

    async def pump() -> None:
        while True:
            ev = await q.get()
            await ws.send_str(_event_json(ev))

    pump_task = asyncio.create_task(pump())
    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                    if not isinstance(data, dict):
                        raise ValueError("expected an object")
                    reply = await _handle_message(app, data)
                except Exception as e:  # noqa: BLE001
                    reply = {"type": "ack", "ok": False, "error": str(e)}
                await ws.send_str(json.dumps(reply))
            elif msg.type == WSMsgType.ERROR:
                break
    finally:
        pump_task.cancel()
        BUS.drop_queue(q)
        app[K_SOCKETS].discard(ws)
    return ws


async def sse_handler(request: web.Request) -> web.StreamResponse:
    resp = web.StreamResponse(
        headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )
    await resp.prepare(request)
    q = BUS.queue()
    try:
        hello = json.dumps({"kind": "hello", "ts": time.time(), **request.app[K_TRACKER].snapshot()}, default=str)
        await resp.write(f"data: {hello}\n\n".encode())
        once = request.query.get("once") == "1"  # for tests
        while not once:
            try:
                ev = await asyncio.wait_for(q.get(), timeout=15)
                await resp.write(f"data: {_event_json(ev)}\n\n".encode())
            except asyncio.TimeoutError:
                await resp.write(b": keepalive\n\n")
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        BUS.drop_queue(q)
    return resp


async def api_state(request: web.Request) -> web.Response:
    snap = request.app[K_TRACKER].snapshot()
    try:
        from incanta.core.confirm import BROKER

        snap["broker_pending"] = BROKER.pending
    except Exception:  # noqa: BLE001
        pass
    try:
        from incanta.brain.llm import resolve_settings

        s = resolve_settings("main")
        snap["llm"] = {"provider": s.provider, "model": s.model}
    except Exception:  # noqa: BLE001
        snap["llm"] = None
    try:
        from incanta.config import get_config

        snap["mode"] = get_config().get("safety.mode", "normal")
        snap["dry_run"] = bool(get_config().get("safety.dry_run", False))
    except Exception:  # noqa: BLE001
        pass
    from incanta import __version__

    snap["version"] = __version__
    snap["clients"] = len(request.app[K_SOCKETS])
    return web.json_response(snap, dumps=lambda o: json.dumps(o, default=str))


async def api_tools(request: web.Request) -> web.Response:
    from incanta.core.tools import REGISTRY

    if len(REGISTRY) == 0:
        try:
            import incanta.tools as tools_pkg

            loader = getattr(tools_pkg, "load_all", None)
            if loader:
                await asyncio.to_thread(loader)
        except Exception:  # noqa: BLE001
            log.debug("tool load failed", exc_info=True)
    out = [
        {
            "name": t.name,
            "description": t.description,
            "category": t.category,
            "risk": int(t.risk),
            "risk_name": t.risk.name.lower(),
            "parameters": t.parameters,
            "llm_visible": t.llm_visible,
        }
        for t in REGISTRY.all()
    ]
    return web.json_response({"count": len(out), "tools": out})


def tail_audit(path: Path, limit: int) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    limit = max(1, min(limit, 2000))
    with path.open("rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        block = min(size, max(65536, limit * 600))
        fh.seek(size - block)
        data = fh.read().decode("utf-8", "replace")
    lines = data.splitlines()
    if block < size:
        lines = lines[1:]  # first line may be partial
    out: list[dict[str, Any]] = []
    for line in lines[-limit:]:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


async def api_audit(request: web.Request) -> web.Response:
    from incanta.config import get_config

    try:
        limit = int(request.query.get("limit", "100"))
    except ValueError:
        limit = 100
    entries = await asyncio.to_thread(tail_audit, get_config().state_dir / "audit.jsonl", limit)
    return web.json_response({"entries": entries})


def recent_timings(limit: int = 50) -> dict[str, Any]:
    """Latency timelines: the live clock's turns, else the last recorded run."""
    from incanta.core import clock

    live = clock.get_clock()
    turns = live.recent(limit) if live is not None else []
    if not turns:
        path = clock.resolve_run("last")
        turns = clock.load_run(path)[-limit:] if path is not None else []
    return {"turns": turns, "summary": clock.summarize(turns), "clocks": list(clock.CLOCKS)}


async def api_timings(request: web.Request) -> web.Response:
    try:
        limit = int(request.query.get("limit", "50"))
    except ValueError:
        limit = 50
    return web.json_response(await asyncio.to_thread(recent_timings, max(1, min(limit, 500))))


async def _json_body(request: web.Request) -> dict[str, Any]:
    try:
        data = await request.json()
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


async def api_say(request: web.Request) -> web.Response:
    data = await _json_body(request)
    ok = _do_say(request.app, str(data.get("text", "")))
    return web.json_response({"ok": ok}, status=200 if ok else 400)


async def api_confirm(request: web.Request) -> web.Response:
    data = await _json_body(request)
    return web.json_response({"ok": _do_confirm(bool(data.get("approved")), data.get("id"), data.get("how"))})


UI_ACTIONS = {"open_input"}


async def api_ui(request: web.Request) -> web.Response:
    """Ask the overlay to do something, e.g. open its text box from a hotkey."""
    action = str((await _json_body(request)).get("action", ""))
    if action not in UI_ACTIONS:
        return web.json_response({"ok": False, "error": f"unknown action {action!r}"}, status=400)
    BUS.emit("ui", action=action)
    return web.json_response({"ok": True})


async def api_interrupt(request: web.Request) -> web.Response:
    await _do_interrupt(request.app)
    return web.json_response({"ok": True})


# --- audio ------------------------------------------------------------------


def decode_audio(blob: bytes) -> Any:
    """Decode any browser recording to float32 mono 16 kHz (numpy array)."""
    import numpy as np

    if shutil.which("ffmpeg"):
        proc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1"],
            input=blob,
            capture_output=True,
            timeout=60,
        )
        if proc.returncode == 0:
            return np.frombuffer(proc.stdout, dtype=np.float32).copy()
        log.debug("ffmpeg failed: %s", proc.stderr[-300:])
    if blob[:4] == b"RIFF":
        with wave.open(io.BytesIO(blob)) as wf:
            sr, ch, width = wf.getframerate(), wf.getnchannels(), wf.getsampwidth()
            raw = wf.readframes(wf.getnframes())
        if width != 2:
            raise ValueError("only 16-bit WAV is supported without ffmpeg")
        audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        if ch > 1:
            audio = audio.reshape(-1, ch).mean(axis=1)
        if sr != 16000 and len(audio):
            n = int(len(audio) * 16000 / sr)
            audio = np.interp(np.linspace(0, len(audio) - 1, n), np.arange(len(audio)), audio).astype(np.float32)
        return audio
    raise ValueError("cannot decode this audio: install ffmpeg (webm/opus needs it)")


async def api_audio(request: web.Request) -> web.Response:
    blob = await request.read()
    if not blob:
        return web.json_response({"ok": False, "error": "empty body"}, status=400)
    if len(blob) > MAX_AUDIO_BYTES:
        return web.json_response({"ok": False, "error": "audio too large"}, status=413)
    try:
        audio = await asyncio.to_thread(decode_audio, blob)
        from incanta.voice.stt import get_stt

        BUS.emit("state", state="thinking")
        text = (await asyncio.to_thread(get_stt().transcribe, audio) or "").strip()
    except ImportError as e:
        BUS.emit("state", state="idle")
        return web.json_response({"ok": False, "error": f"speech-to-text unavailable ({e}); install incanta[voice]"}, status=501)
    except Exception as e:  # noqa: BLE001
        BUS.emit("state", state="idle")
        return web.json_response({"ok": False, "error": str(e)}, status=400)
    if not text:
        BUS.emit("state", state="idle")
        return web.json_response({"ok": False, "error": "heard nothing", "text": ""})
    _do_say(request.app, text)
    return web.json_response({"ok": True, "text": text})


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------


def make_app(submit: SubmitFn, interrupt: InterruptFn | None = None, *, token: str | None = None) -> web.Application:
    app = web.Application(middlewares=[_auth_mw], client_max_size=MAX_AUDIO_BYTES + 1024)
    app[K_SUBMIT] = submit
    app[K_INTERRUPT] = interrupt
    app[K_TOKEN] = token or None
    tracker = StateTracker()
    app[K_TRACKER] = tracker
    app[K_TASKS] = set()
    app[K_SOCKETS] = set()

    async def on_startup(_: web.Application) -> None:
        tracker.attach()

    async def on_shutdown(a: web.Application) -> None:
        tracker.detach()
        for ws in list(a[K_SOCKETS]):
            await ws.close()
        for t in list(a[K_TASKS]):
            t.cancel()

    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    app.router.add_get("/", index)
    app.router.add_get("/manifest.json", manifest)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/events", sse_handler)
    app.router.add_get("/api/state", api_state)
    app.router.add_get("/api/tools", api_tools)
    app.router.add_get("/api/audit", api_audit)
    app.router.add_get("/api/timings", api_timings)
    app.router.add_post("/api/say", api_say)
    app.router.add_post("/api/confirm", api_confirm)
    app.router.add_post("/api/interrupt", api_interrupt)
    app.router.add_post("/api/ui", api_ui)
    app.router.add_post("/api/audio", api_audio)
    return app


async def start(
    submit: SubmitFn,
    interrupt: InterruptFn | None = None,
    host: str = "127.0.0.1",
    port: int = 7777,
    *,
    token: str | None = None,
) -> web.AppRunner:
    """Start the dashboard in the running loop. Returns the runner (``await runner.cleanup()`` to stop)."""
    if host not in ("127.0.0.1", "localhost", "::1") and not token:
        raise ValueError("refusing to listen beyond localhost without a token")
    app = make_app(submit, interrupt, token=token)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    log.info("Incanta dashboard on http://%s:%d", host, port)
    return runner


# ---------------------------------------------------------------------------
# Standalone `incanta serve`
# ---------------------------------------------------------------------------


def lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # no packet is sent
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def print_qr(url: str) -> None:
    from rich.console import Console

    con = Console()
    if shutil.which("qrencode"):
        try:
            out = subprocess.run(["qrencode", "-t", "UTF8", "-m", "2", url], capture_output=True, text=True, timeout=5).stdout
            if out:
                con.print(out, highlight=False, markup=False)
                return
        except Exception:  # noqa: BLE001
            pass
    try:
        from incanta.ui.qr import render_text

        con.print(render_text(url), highlight=False, markup=False)
    except Exception:  # noqa: BLE001
        con.print("[dim](install qrencode to show a QR code)[/]")


def _make_agent_submit() -> tuple[SubmitFn, InterruptFn]:
    from incanta.core.confirm import BROKER
    from incanta.core.context import ToolContext

    try:
        from incanta.brain.agent import IncantaAgent
    except ImportError as e:
        async def no_agent(text: str) -> None:
            BUS.emit("transcript", text=text, final=True)
            BUS.emit("reply", text=f"The agent is not available ({e}).", final=True)

        return no_agent, lambda: None

    async def confirm(prompt: str, risk: int) -> bool:
        return await BROKER.wait(prompt, risk)

    ctx = ToolContext.from_config(confirm_fn=confirm, origin="web")
    agent = IncantaAgent(ctx)
    lock = asyncio.Lock()

    async def submit(text: str) -> None:
        async with lock:
            seen_final = False

            def watch(ev: Event) -> None:
                nonlocal seen_final
                if ev.data.get("final"):
                    seen_final = True

            unsub = BUS.subscribe(watch, {"reply"})
            BUS.emit("transcript", text=text, final=True)
            chunks: list[str] = []
            try:
                async for chunk in agent.run_turn(text):
                    if chunk:
                        chunks.append(str(chunk))
            finally:
                unsub()
            if not seen_final:
                BUS.emit("reply", text="".join(chunks).strip(), final=True)
            BUS.emit("state", state="idle")

    def interrupt() -> None:
        BROKER.cancel_all()
        agent.interrupt()

    return submit, interrupt


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="incanta serve", description="Web dashboard and phone remote (text chat with Incanta).")
    p.add_argument("--host", default=None, help="bind address (default 127.0.0.1, or 0.0.0.0 with --lan)")
    p.add_argument("--port", type=int, default=None)
    p.add_argument("--lan", action="store_true", help="listen on the LAN for your phone (token required)")
    p.add_argument("--token", default=None, help="use this token instead of a random one")
    p.add_argument("--open", action="store_true", help="open the dashboard in a browser")
    args = p.parse_args(argv)

    from rich.console import Console

    from incanta.config import get_config

    cfg = get_config()
    lan = args.lan or bool(cfg.get("ui.lan", False))
    port = args.port or int(cfg.get("ui.port", 7777))
    host = args.host or ("0.0.0.0" if lan else cfg.get("ui.host", "127.0.0.1"))
    token = None
    if host not in ("127.0.0.1", "localhost", "::1"):
        token = args.token or cfg.get("ui.token") or secrets.token_urlsafe(16)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    con = Console()

    async def run() -> None:
        submit, interrupt = _make_agent_submit()
        runner = await start(submit, interrupt, host, port, token=token)
        local = f"http://127.0.0.1:{port}/" + (f"?token={token}" if token else "")
        con.print(f"[bold magenta]Incanta[/] dashboard  [link={local}]{local}[/link]")
        if token:
            remote = f"http://{lan_ip()}:{port}/?token={token}"
            con.print(f"Phone remote     [bold]{remote}[/]")
            print_qr(remote)
            con.print("[dim]Text works over plain HTTP. The phone mic needs HTTPS (e.g. `tailscale serve`).[/]")
        if args.open:
            subprocess.Popen(["xdg-open", local], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            await asyncio.Event().wait()
        finally:
            await runner.cleanup()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    except OSError as e:
        con.print(f"[red]Cannot start server:[/] {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
