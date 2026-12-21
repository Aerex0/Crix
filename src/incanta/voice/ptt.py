"""Push-to-talk and remote control of a running voice runtime.

``incanta run`` listens on a unix socket (``$XDG_RUNTIME_DIR/incanta/voice.sock``)
and on signals:

    incanta ptt            toggle: start listening / finish the utterance / interrupt a reply
    incanta ptt start      hold-to-talk press (listens until `stop`, no auto end-pointing)
    incanta ptt stop       hold-to-talk release
    incanta ptt cancel     stop talking/listening, back to idle
    incanta ptt dictate    toggle dictation
    incanta ptt status     print the runtime state

    kill -USR1 <pid>    same as `incanta ptt`
    kill -USR2 <pid>    same as `incanta ptt cancel`

Hyprland example (hold Super+Space to talk):
    bind  = SUPER, space, exec, incanta ptt start
    bindr = SUPER, space, exec, incanta ptt stop
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import sys
from pathlib import Path
from typing import Awaitable, Callable

log = logging.getLogger("incanta.voice.ptt")

COMMANDS = ("toggle", "start", "stop", "cancel", "dictate", "status")
Handler = Callable[[str], Awaitable[str]]


def socket_path() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/incanta-{os.getuid()}"
    p = Path(base) / "incanta"
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    return p / "voice.sock"


async def serve(handler: Handler, path: Path | None = None) -> asyncio.AbstractServer:
    """Start the control socket. ``handler(cmd) -> reply`` runs on the event loop."""
    path = path or socket_path()
    if path.exists():
        if _alive(path):
            raise RuntimeError(f"another incanta runtime is listening on {path}")
        path.unlink()

    async def on_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = (await asyncio.wait_for(reader.readline(), 2.0)).decode().strip().lower() or "toggle"
            reply = await handler(line) if line in COMMANDS else f"unknown command {line!r}"
            writer.write((reply + "\n").encode())
            await writer.drain()
        except Exception as exc:  # noqa: BLE001
            log.debug("ptt client error: %s", exc)
        finally:
            writer.close()

    server = await asyncio.start_unix_server(on_client, path=str(path))
    os.chmod(path, 0o600)
    return server


def _alive(path: Path) -> bool:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            s.connect(str(path))
            s.sendall(b"status\n")
            return bool(s.recv(64))
    except OSError:
        return False


def send(command: str = "toggle", path: Path | None = None, timeout: float = 3.0) -> str:
    path = path or socket_path()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(str(path))
        s.sendall((command + "\n").encode())
        data = b""
        while chunk := s.recv(4096):
            data += chunk
    return data.decode().strip()


def main(argv: list[str] | None = None) -> int:
    """`incanta ptt [toggle|start|stop|cancel|dictate|status]`."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd = (args[0] if args else "toggle").lower()
    if cmd not in COMMANDS:
        print(f"usage: incanta ptt [{'|'.join(COMMANDS)}]", file=sys.stderr)
        return 2
    try:
        reply = send(cmd)
    except (FileNotFoundError, ConnectionRefusedError):
        print("incanta is not running (start it with `incanta run`)", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"incanta ptt: {exc}", file=sys.stderr)
        return 1
    if reply:
        print(reply)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
