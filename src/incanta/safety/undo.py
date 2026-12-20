"""Undo journal: ``state_dir/undo.jsonl``.

Anything reversible records an entry: ``record(kind, description, **data)``.
``undo_last()`` reverts the newest entry that is not undone yet.

Built-in kinds: trash, move, copy, write, mkdir. Other modules register
handlers for their own kinds (lazily, as "module:function" strings, so the
CLI can undo without importing everything):

    undo.register("volume", "incanta.system.audio:undo_volume")

CLI: ``incanta undo`` (undo the last action), ``incanta undo --list``, ``incanta undo 3``.
"""

from __future__ import annotations

import importlib
import json
import os
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

_LOCK = threading.Lock()
_HANDLERS: dict[str, Callable[[dict[str, Any]], str] | str] = {
    "volume": "incanta.system.audio:undo_volume",
    "brightness": "incanta.system.display:undo_brightness",
}


def register(kind: str, handler: Callable[[dict[str, Any]], str] | str) -> None:
    """Handler receives the entry's ``data`` dict and returns a spoken summary."""
    _HANDLERS[kind] = handler


def _state_dir() -> Path:
    from incanta.config import get_config

    return get_config().state_dir


def journal_path() -> Path:
    return _state_dir() / "undo.jsonl"


def backup_dir() -> Path:
    d = _state_dir() / "undo_files"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


def _load() -> list[dict[str, Any]]:
    p = journal_path()
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def _save(entries: list[dict[str, Any]]) -> None:
    try:
        from incanta.system._util import cfg

        limit = int(cfg("undo.max_entries", 200))
    except Exception:  # noqa: BLE001
        limit = 200
    entries = entries[-limit:]
    p = journal_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(e, default=str) + "\n" for e in entries), encoding="utf-8")
    os.replace(tmp, p)
    keep = {e.get("data", {}).get("backup") for e in entries}
    bdir = _state_dir() / "undo_files"
    if bdir.is_dir():
        for f in bdir.iterdir():
            if str(f) not in keep:
                try:
                    f.unlink()
                except OSError:
                    pass


def record(kind: str, description: str, **data: Any) -> str:
    entry = {"id": uuid.uuid4().hex[:8], "ts": time.time(), "kind": kind,
             "description": description, "data": data, "undone": False}
    with _LOCK:
        entries = _load()
        entries.append(entry)
        _save(entries)
    return entry["id"]


def list_entries(limit: int = 10, include_undone: bool = False) -> list[dict[str, Any]]:
    entries = [e for e in _load() if include_undone or not e.get("undone")]
    return list(reversed(entries))[:limit]


def backup_file(path: str | Path) -> str | None:
    """Copy a file into the undo store before it is overwritten. Returns the backup path."""
    path = Path(path)
    if not path.is_file():
        return None
    if path.stat().st_size > 50 * 1024 * 1024:
        return None
    dest = backup_dir() / f"{uuid.uuid4().hex[:10]}-{path.name}"
    shutil.copy2(path, dest)
    return str(dest)


# ---------------------------------------------------------------------------
# Built-in handlers
# ---------------------------------------------------------------------------

def _undo_trash(data: dict[str, Any]) -> str:
    from incanta.safety import trash

    restored = [trash.restore(it) for it in data.get("items", [])]
    return f"Restored {len(restored)} item{'s' * (len(restored) != 1)} from the trash."


def _undo_move(data: dict[str, Any]) -> str:
    moved = 0
    for src, dst in reversed(data.get("pairs", [])):
        if not os.path.lexists(dst):
            raise FileNotFoundError(f"{dst} no longer exists")
        if os.path.lexists(src):
            raise FileExistsError(f"{src} exists again, not overwriting it")
        Path(src).parent.mkdir(parents=True, exist_ok=True)
        shutil.move(dst, src)
        moved += 1
    return f"Moved {moved} item{'s' * (moved != 1)} back."


def _undo_copy(data: dict[str, Any]) -> str:
    from incanta.safety import trash

    created = [p for p in data.get("created", []) if os.path.lexists(p)]
    if created:
        trash.trash(created, record=False)
    return f"Removed the {len(created)} cop{'ies' if len(created) != 1 else 'y'} (they're in the trash)."


def _undo_write(data: dict[str, Any]) -> str:
    path = data["path"]
    backup = data.get("backup")
    if backup:
        shutil.copy2(backup, path)
        return f"Restored the previous version of {Path(path).name}."
    if data.get("created") and os.path.exists(path):
        from incanta.safety import trash

        trash.trash([path], record=False)
        return f"Removed {Path(path).name} (it's in the trash)."
    raise RuntimeError("no previous version was saved")


def _undo_mkdir(data: dict[str, Any]) -> str:
    path = data["path"]
    try:
        os.rmdir(path)
    except OSError as e:
        raise RuntimeError(f"{Path(path).name} is not empty any more") from e
    return f"Removed the folder {Path(path).name}."


_HANDLERS.update({"trash": _undo_trash, "move": _undo_move, "copy": _undo_copy,
                  "write": _undo_write, "mkdir": _undo_mkdir})


def _resolve(kind: str) -> Callable[[dict[str, Any]], str]:
    h = _HANDLERS.get(kind)
    if h is None:
        raise RuntimeError(f"I don't know how to undo '{kind}'")
    if isinstance(h, str):
        mod, _, fn = h.partition(":")
        h = getattr(importlib.import_module(mod), fn)
        _HANDLERS[kind] = h
    return h


def undo(entry_id: str) -> str:
    with _LOCK:
        entries = _load()
        entry = next((e for e in entries if e["id"] == entry_id), None)
        if entry is None:
            raise KeyError(f"no undo entry {entry_id}")
        if entry.get("undone"):
            return f"'{entry['description']}' was already undone."
        msg = _resolve(entry["kind"])(entry.get("data", {}))
        entry["undone"] = True
        _save(entries)
    return msg


def undo_last(count: int = 1) -> str:
    msgs = []
    for e in list_entries(limit=max(1, count)):
        try:
            msgs.append(f"Undid {e['description']}: {undo(e['id'])}")
        except Exception as ex:  # noqa: BLE001
            msgs.append(f"Couldn't undo {e['description']}: {ex}")
            break
    return " ".join(msgs) or "There's nothing to undo."


def _age(ts: float) -> str:
    s = int(time.time() - ts)
    if s < 60:
        return f"{s}s ago"
    if s < 3600:
        return f"{s // 60}m ago"
    if s < 86400:
        return f"{s // 3600}h ago"
    return f"{s // 86400}d ago"


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="incanta undo", description="Undo recent Incanta actions.")
    ap.add_argument("count", nargs="?", type=int, default=1, help="how many actions to undo")
    ap.add_argument("--list", "-l", action="store_true", help="show recent undoable actions")
    ap.add_argument("--id", help="undo one specific entry")
    args = ap.parse_args(argv or [])
    if args.list:
        entries = list_entries(limit=20, include_undone=True)
        if not entries:
            print("Nothing recorded yet.")
        for e in entries:
            mark = "undone" if e.get("undone") else "      "
            print(f"{e['id']}  {mark}  {_age(e['ts']):>8}  {e['kind']:<10} {e['description']}")
        return 0
    try:
        print(undo(args.id) if args.id else undo_last(args.count))
    except Exception as e:  # noqa: BLE001
        print(f"Undo failed: {e}")
        return 1
    return 0
