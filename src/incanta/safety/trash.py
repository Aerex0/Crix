"""Freedesktop.org trash (https://specifications.freedesktop.org/trash-spec/).

Files on the home filesystem go to ``$XDG_DATA_HOME/Trash/{files,info}``; files
on other filesystems go to ``$topdir/.Trash-$uid``. If neither works, ``gio
trash`` is used. Every trash operation can be recorded in the undo journal.
"""

from __future__ import annotations

import datetime as _dt
import os
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import quote, unquote


@dataclass
class TrashedItem:
    original: str
    trashed: str        # path inside Trash/files ("" if unknown, e.g. via gio)
    info: str           # path of the .trashinfo file ("" if unknown)
    deleted_at: str = ""

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def home_trash() -> Path:
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    return base / "Trash"


def _mount_point(path: Path) -> Path:
    path = path.resolve() if path.exists() else path
    while not os.path.ismount(path) and path != path.parent:
        path = path.parent
    return path


def _ensure(trash: Path) -> None:
    (trash / "files").mkdir(parents=True, exist_ok=True, mode=0o700)
    (trash / "info").mkdir(parents=True, exist_ok=True, mode=0o700)


def _trash_dir_for(path: Path) -> tuple[Path, Path | None]:
    """(trash dir, topdir for relative Path= or None for absolute)."""
    home = home_trash()
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        if os.lstat(path).st_dev == os.stat(home).st_dev:
            return home, None
    except OSError:
        pass
    top = _mount_point(path.parent)
    uid = os.getuid()
    shared = top / ".Trash"
    try:
        st = os.lstat(shared)
        if not os.path.islink(shared) and st.st_mode & 0o1000:  # sticky bit required by spec
            d = shared / str(uid)
            _ensure(d)
            return d, top
    except OSError:
        pass
    d = top / f".Trash-{uid}"
    _ensure(d)
    return d, top


def _write_info(trash: Path, name: str, rel_or_abs: str, when: str) -> tuple[str, Path]:
    """Atomically reserve a unique name by creating its .trashinfo (spec §'Contents')."""
    stem, ext = os.path.splitext(name)
    if name.startswith(".") and not ext:
        stem, ext = name, ""
    n = 1
    while True:
        candidate = name if n == 1 else f"{stem}.{n}{ext}"
        info = trash / "info" / f"{candidate}.trashinfo"
        try:
            fd = os.open(info, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            n += 1
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"[Trash Info]\nPath={quote(rel_or_abs, safe='/')}\nDeletionDate={when}\n")
        if (trash / "files" / candidate).exists() or os.path.lexists(trash / "files" / candidate):
            os.unlink(info)
            n += 1
            continue
        return candidate, info


def _trash_native(path: Path) -> TrashedItem:
    trash, top = _trash_dir_for(path)
    _ensure(trash)
    when = _dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    stored = str(path) if top is None else os.path.relpath(path, top)
    name, info = _write_info(trash, path.name, stored, when)
    dest = trash / "files" / name
    try:
        os.rename(path, dest)
    except OSError:
        os.unlink(info)
        raise
    return TrashedItem(str(path), str(dest), str(info), when)


def _trash_gio(path: Path) -> TrashedItem:
    if not shutil.which("gio"):
        raise OSError(f"cannot trash {path}: no usable trash directory and gio is not installed")
    cp = subprocess.run(["gio", "trash", "--", str(path)], capture_output=True, text=True, timeout=30)
    if cp.returncode != 0:
        raise OSError(cp.stderr.strip() or f"gio trash failed for {path}")
    found = find_in_trash(str(path))
    if found:
        return found[-1]
    return TrashedItem(str(path), "", "", _dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S"))


def trash(paths: list[str] | str, record: bool = True, description: str | None = None) -> list[TrashedItem]:
    """Move paths to the trash. Records one undo entry for the batch when ``record``."""
    if isinstance(paths, (str, os.PathLike)):
        paths = [str(paths)]
    items: list[TrashedItem] = []
    errors: list[str] = []
    for p in paths:
        path = Path(os.path.abspath(os.path.expanduser(str(p))))
        if not os.path.lexists(path):
            errors.append(f"{path} does not exist")
            continue
        if path == Path.home() or str(path) == "/" or home_trash() in [path, *path.parents]:
            errors.append(f"refusing to trash {path}")
            continue
        try:
            backend = _backend()
            items.append(_trash_gio(path) if backend == "gio" else _trash_native(path))
        except OSError:
            try:
                items.append(_trash_gio(path))
            except OSError as e:
                errors.append(str(e))
    if record and items:
        from incanta.safety import undo

        names = ", ".join(Path(i.original).name for i in items[:3])
        undo.record("trash", description or f"trash {names}" + (f" and {len(items) - 3} more" if len(items) > 3 else ""),
                    items=[i.to_dict() for i in items])
    if errors and not items:
        raise OSError("; ".join(errors))
    return items


def _backend() -> str:
    try:
        from incanta.system._util import cfg

        return str(cfg("trash.backend", "auto"))
    except Exception:  # noqa: BLE001
        return "auto"


def _parse_info(info: Path, trash: Path) -> TrashedItem | None:
    try:
        text = info.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    path = when = ""
    for line in text.splitlines():
        if line.startswith("Path="):
            path = unquote(line[5:])
        elif line.startswith("DeletionDate="):
            when = line[13:]
    if not path:
        return None
    if not path.startswith("/"):
        top = trash.parent if trash.name.startswith(".Trash-") else trash.parent.parent
        path = str(top / path)
    name = info.name[: -len(".trashinfo")]
    return TrashedItem(path, str(trash / "files" / name), str(info), when)


def list_trash(trash: Path | None = None) -> list[TrashedItem]:
    """Items in the home trash (or the given trash dir), newest first."""
    trash = trash or home_trash()
    items = []
    info_dir = trash / "info"
    if info_dir.is_dir():
        for info in info_dir.glob("*.trashinfo"):
            it = _parse_info(info, trash)
            if it:
                items.append(it)
    items.sort(key=lambda i: i.deleted_at, reverse=True)
    return items


def find_in_trash(original: str) -> list[TrashedItem]:
    original = os.path.abspath(os.path.expanduser(original))
    return [i for i in reversed(list_trash()) if i.original == original]


def restore(item: TrashedItem | dict[str, str]) -> str:
    """Move a trashed item back. Returns the restored path (renamed if the original is taken)."""
    if isinstance(item, dict):
        item = TrashedItem(**item)
    if not item.trashed:
        found = find_in_trash(item.original)
        if not found:
            raise FileNotFoundError(f"{item.original} is no longer in the trash")
        item = found[-1]
    src = Path(item.trashed)
    if not os.path.lexists(src):
        raise FileNotFoundError(f"{Path(item.original).name} is no longer in the trash")
    dest = Path(item.original)
    if os.path.lexists(dest):
        stem, ext = os.path.splitext(dest.name)
        n = 1
        while True:
            cand = dest.with_name(f"{stem} (restored{'' if n == 1 else ' ' + str(n)}){ext}")
            if not os.path.lexists(cand):
                dest = cand
                break
            n += 1
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dest))
    try:
        os.unlink(item.info)
    except OSError:
        pass
    return str(dest)
