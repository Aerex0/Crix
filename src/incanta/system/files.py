"""Files: find (fuzzy + recency), open, read, write, move/copy/rename with undo,
trash-first delete, folders and archives."""

from __future__ import annotations

import datetime as dt
import fnmatch
import os
import re
import shutil
import tarfile
import zipfile
from pathlib import Path
from typing import Any

from incanta.safety.shell import is_critical_path, is_system_path
from incanta.system import _util
from incanta.system._util import CommandError, user_path

KINDS: dict[str, list[str]] = {
    "pdf": ["pdf"],
    "image": ["png", "jpg", "jpeg", "gif", "webp", "svg", "heic", "bmp", "tiff", "avif"],
    "video": ["mp4", "mkv", "webm", "mov", "avi", "m4v"],
    "audio": ["mp3", "flac", "ogg", "opus", "wav", "m4a", "aac"],
    "document": ["pdf", "doc", "docx", "odt", "rtf", "txt", "md", "epub", "pptx", "ppt", "odp", "xlsx", "xls", "ods", "csv"],
    "spreadsheet": ["xlsx", "xls", "ods", "csv"],
    "presentation": ["pptx", "ppt", "odp", "key"],
    "archive": ["zip", "tar", "gz", "tgz", "xz", "zst", "7z", "rar", "bz2"],
    "code": ["py", "js", "ts", "tsx", "rs", "go", "c", "cpp", "h", "java", "kt", "rb", "sh", "lua", "zig"],
    "text": ["txt", "md", "log", "conf", "ini", "toml", "yaml", "yml", "json"],
    "ebook": ["epub", "mobi", "azw3", "pdf"],
    "iso": ["iso", "img"],
    "package": ["deb", "rpm", "appimage", "flatpakref", "pkg.tar.zst"],
}
KIND_ALIASES = {"images": "image", "photo": "image", "photos": "image", "picture": "image", "pictures": "image",
                "screenshot": "image", "screenshots": "image", "videos": "video", "movie": "video", "movies": "video",
                "song": "audio", "songs": "audio", "music": "audio", "documents": "document", "doc": "document",
                "docs": "document", "pdfs": "pdf", "zip": "archive", "archives": "archive", "spreadsheets": "spreadsheet",
                "slides": "presentation", "book": "ebook", "books": "ebook"}
STOP = {"the", "a", "an", "my", "file", "files", "that", "i", "which", "from", "in", "on", "of", "named", "called",
        "downloaded", "saved", "made", "created", "got", "with", "for", "folder"}

SENSITIVE = ["~/.ssh/*", "~/.gnupg/*", "*.pem", "*.key", "*id_rsa*", "*id_ed25519*", "*.env", ".env*", "*.kdbx",
             "~/.config/incanta/.env", "~/.netrc", "~/.aws/credentials", "~/.docker/config.json", "*credentials*",
             "*secret*", "~/.local/share/keyrings/*", "/etc/shadow", "/etc/gshadow", "*/cookies*", "*Login Data*",
             "~/.password-store/*", "*.p12", "*.pfx", "~/.git-credentials", "~/.pgpass"]


# ---------------------------------------------------------------------------
# Recency
# ---------------------------------------------------------------------------

_UNITS = {"min": 60, "minute": 60, "m": 60, "h": 3600, "hr": 3600, "hour": 3600, "d": 86400, "day": 86400,
          "w": 604800, "week": 604800, "month": 2592000, "mo": 2592000, "y": 31536000, "year": 31536000}


def parse_when(text: str | None, now: dt.datetime | None = None) -> tuple[dt.datetime | None, dt.datetime | None]:
    """'yesterday' -> (yesterday 00:00, today 00:00); '3 days' -> (now-3d, None)."""
    if not text:
        return None, None
    now = now or dt.datetime.now()
    t = text.lower().strip()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if t in {"today", "this morning", "tonight"}:
        return midnight, None
    if t in {"yesterday", "last night"}:
        return midnight - dt.timedelta(days=1), midnight
    if t in {"recent", "recently", "just now", "lately"}:
        return now - dt.timedelta(days=3), None
    if t in {"this week", "last week", "past week", "a week", "week"}:
        return now - dt.timedelta(days=7), None
    if t in {"this month", "last month", "past month", "month"}:
        return now - dt.timedelta(days=31), None
    if t in {"this year", "last year", "past year"}:
        return now - dt.timedelta(days=365), None
    m = re.search(r"(\d+|an?|one|two|three|four|five|six|seven|ten)?\s*(minutes?|mins?|m|hours?|hrs?|h|days?|d|weeks?|w|months?|mo|years?|y)\b", t)
    if m:
        words = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "ten": 10}
        n_raw = m.group(1) or "1"
        n = int(n_raw) if n_raw.isdigit() else words.get(n_raw, 1)
        unit = m.group(2).rstrip("s") if m.group(2) not in {"s"} else "s"
        secs = _UNITS.get(unit, _UNITS.get(unit[:1], 86400))
        return now - dt.timedelta(seconds=n * secs), None
    raise CommandError(f"I don't understand the time '{text}'. Try 'today', 'yesterday' or '3 days'.")


# ---------------------------------------------------------------------------
# Find
# ---------------------------------------------------------------------------

def _split_query(query: str, kind: str | None) -> tuple[list[str], list[str]]:
    exts: list[str] = []
    if kind:
        k = KIND_ALIASES.get(kind.lower(), kind.lower())
        exts = KINDS.get(k, [k.lstrip(".")])
    words: list[str] = []
    for w in re.findall(r"[\w.\-]+", query.lower()):
        k = KIND_ALIASES.get(w, w)
        if k in KINDS and not kind:
            exts = KINDS[k]
            continue
        if w in STOP:
            continue
        words.append(w)
    return words, exts


def _roots(path: str | None) -> list[Path]:
    if path:
        return [user_path(path)]
    roots = _util.cfg("files.search_roots", ["~"]) or ["~"]
    return [user_path(r) for r in roots]


def _fd(pattern: str, roots: list[Path], exts: list[str], after: dt.datetime | None,
        before: dt.datetime | None, limit: int, dirs: bool) -> list[str]:
    fd = _util.which("fd") or _util.which("fdfind")
    if not fd:
        return []
    argv = [fd, "--absolute-path", "--color", "never", "-i", "--max-results", str(limit),
            "--type", "d" if dirs else "f", "--exclude", "node_modules", "--exclude", ".git",
            "--exclude", "__pycache__", "--exclude", ".venv"]
    for e in exts:
        argv += ["-e", e]
    if after:
        argv += ["--changed-after", after.strftime("%Y-%m-%d %H:%M:%S")]
    if before:
        argv += ["--changed-before", before.strftime("%Y-%m-%d %H:%M:%S")]
    argv += ["--", pattern, *map(str, roots)]
    return [ln for ln in _util.run(argv, timeout=15).out.splitlines() if ln]


def _find(word: str, roots: list[Path], exts: list[str], after: dt.datetime | None,
          before: dt.datetime | None, limit: int, dirs: bool) -> list[str]:
    argv = ["find", *map(str, roots), "-xdev", "(", "-name", ".*", "-o", "-name", "node_modules", ")", "-prune",
            "-o", "-type", "d" if dirs else "f"]
    if word:
        argv += ["-iname", f"*{word}*"]
    if exts:
        argv += ["("]
        for i, e in enumerate(exts):
            argv += (["-o"] if i else []) + ["-iname", f"*.{e}"]
        argv += [")"]
    if after:
        argv += ["-newermt", after.strftime("%Y-%m-%d %H:%M:%S")]
    if before:
        argv += ["!", "-newermt", before.strftime("%Y-%m-%d %H:%M:%S")]
    argv += ["-print"]
    return _util.run(argv, timeout=20).out.splitlines()[:limit]


def _locate(words: list[str], limit: int) -> list[str]:
    tool = _util.which("plocate") or _util.which("locate")
    if not tool or not words:
        return []
    home = str(Path.home())
    out = _util.run([tool, "-i", "-l", str(limit * 5), *words], timeout=10).out.splitlines()
    return [p for p in out if p.startswith(home) and "/." not in p[len(home):]][:limit]


def _age(ts: float) -> str:
    s = max(0, int(dt.datetime.now().timestamp() - ts))
    if s < 3600:
        return f"{s // 60} minutes ago"
    if s < 86400:
        return f"{s // 3600} hours ago"
    days = s // 86400
    return "yesterday" if days == 1 else f"{days} days ago"


def find_files(query: str = "", path: str | None = None, kind: str | None = None, modified: str | None = None,
               limit: int = 10, folders: bool = False) -> list[dict[str, Any]]:
    """Fuzzy file search; newest and best-matching first."""
    words, exts = _split_query(query, kind)
    after, before = parse_when(modified)
    roots = [r for r in _roots(path) if r.exists()]
    if not roots:
        raise CommandError(f"{path} doesn't exist.")
    cap = 400
    candidates: list[str] = []
    if words:
        pattern = ".*".join(re.escape(w) for w in words)
        candidates = _fd(pattern, roots, exts, after, before, cap, folders)
        if not candidates:
            longest = max(words, key=len)
            candidates = _fd(re.escape(longest), roots, exts, after, before, cap, folders)
    if not candidates and words:  # typo tolerance: match on word prefixes, rank fuzzily below
        prefixes = sorted({re.escape(w[:3]) for w in words if len(w) >= 3})
        if prefixes:
            candidates = _fd("(" + "|".join(prefixes) + ")", roots, exts, after, before, 3000, folders)
    if not candidates and (exts or after or not words):
        candidates = _fd(".", roots, exts, after, before, 3000, folders)
    if not candidates and not (_util.which("fd") or _util.which("fdfind")):
        candidates = _find(max(words, key=len) if words else "", roots, exts, after, before, cap, folders)
    if not candidates and before is not None:  # "yesterday" was approximate: widen
        return find_files(query, path, kind, None if after is None else f"{(dt.datetime.now() - after).days + 2} days", limit, folders)
    if not candidates and not after and not exts and words:
        candidates = _locate(words, cap)

    q = " ".join(words)
    results = []
    for p in candidates:
        try:
            st = os.stat(p)
        except OSError:
            continue
        name = os.path.basename(p)
        s = _util.score(q, os.path.splitext(name)[0]) if q else 50.0
        if q and s < 55:
            continue
        results.append((s, st.st_mtime, p, st.st_size))
    results.sort(key=lambda r: (-(r[0] // 10), -r[1]))
    return [{"path": p, "name": os.path.basename(p), "size": _util.human_bytes(sz), "bytes": sz,
             "modified": dt.datetime.fromtimestamp(m).strftime("%Y-%m-%d %H:%M"), "age": _age(m)}
            for _, m, p, sz in results[:limit]]


def resolve(target: str, must_exist: bool = True) -> Path:
    """A path, or a fuzzy file name in the search roots ("the budget spreadsheet")."""
    p = user_path(target)
    if p.exists() or not must_exist:
        return p
    hits = find_files(target, limit=2)
    if not hits:
        hits = find_files(target, limit=2, folders=True)
    if not hits:
        raise CommandError(f"I couldn't find '{target}'.")
    return Path(hits[0]["path"])


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------

def is_sensitive(path: Path) -> bool:
    s = str(path)
    home = str(Path.home())
    pats = SENSITIVE + list(_util.cfg("files.sensitive", []) or [])
    for pat in pats:
        pat = pat.replace("~", home, 1) if pat.startswith("~") else pat
        if fnmatch.fnmatch(s, pat) or fnmatch.fnmatch(path.name, pat):
            return True
    return False


def check_writable(path: Path, what: str = "change") -> None:
    s = str(path)
    if is_system_path(s) or s == "/":
        raise CommandError(f"{path} is a system file; I won't {what} it with file tools. "
                           "Ask me to run the exact command with sudo if you really mean it.")
    if is_critical_path(s) or s == str(Path.home()):
        raise CommandError(f"I won't {what} {path}: it's your home folder or another critical folder.")


# ---------------------------------------------------------------------------
# Open / reveal / read / write
# ---------------------------------------------------------------------------

# Window classes of file managers, lowercase. Matched whole or by their last dotted part.
FILE_MANAGER_IDS = frozenset({
    "thunar", "org.kde.dolphin", "dolphin", "org.gnome.nautilus", "nautilus", "nemo", "pcmanfm", "pcmanfm-qt", "caja",
})


def is_file_manager(app_id: str | None) -> bool:
    low = (app_id or "").lower()
    return low in FILE_MANAGER_IDS or low.rsplit(".", 1)[-1] in FILE_MANAGER_IDS


def open_path(path: Path) -> None:
    opener = _util.need("xdg-open", "gio")
    _util.spawn([opener, str(path)] if opener == "xdg-open" else ["gio", "open", str(path)])


def reveal(path: Path) -> None:
    uri = path.resolve().as_uri()
    if _util.which("gdbus"):
        p = _util.run(["gdbus", "call", "--session", "--dest", "org.freedesktop.FileManager1",
                       "--object-path", "/org/freedesktop/FileManager1", "--method",
                       "org.freedesktop.FileManager1.ShowItems", f"['{uri}']", ""], timeout=5)
        if p.ok:
            return
    open_path(path.parent if path.is_file() else path)


def read_text(path: Path, max_chars: int | None = None) -> tuple[str, bool]:
    """(text, truncated). Refuses binary files."""
    max_chars = int(max_chars or _util.cfg("files.read_max_chars", 6000))
    if path.is_dir():
        entries = sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        listing = "\n".join(f"{e.name}{'/' if e.is_dir() else ''}" for e in entries[:200])
        return listing, len(entries) > 200
    with open(path, "rb") as fh:
        raw = fh.read(max_chars * 4 + 1)
    if b"\x00" in raw[:4096]:
        raise CommandError(f"{path.name} is a binary file; I can open it instead.")
    text = raw.decode("utf-8", errors="replace")
    size = path.stat().st_size
    if len(text) <= max_chars and size <= len(raw):
        return text, False
    with open(path, "rb") as fh:
        fh.seek(max(0, size - max_chars // 3))
        tail = fh.read().decode("utf-8", errors="replace")
    head = text[: max_chars * 2 // 3]
    return f"{head}\n… [{_util.human_bytes(size)} file, middle omitted] …\n{tail}", True


def write_text(path: Path, content: str, append: bool = False) -> dict[str, Any]:
    check_writable(path, "write")
    from incanta.safety import undo

    existed = path.exists()
    backup = undo.backup_file(path) if existed else None
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a" if append else "w", encoding="utf-8") as fh:
        fh.write(content)
    undo.record("write", f"{'append to' if append else 'write'} {path.name}", path=str(path), backup=backup,
                created=not existed)
    return {"path": str(path), "created": not existed, "bytes": len(content.encode())}


# ---------------------------------------------------------------------------
# Move / copy / rename / delete / mkdir
# ---------------------------------------------------------------------------

def _dest_for(src: Path, dest: Path) -> Path:
    if dest.is_dir():
        dest = dest / src.name
    if dest.exists():
        raise CommandError(f"{dest} already exists; I won't overwrite it.")
    return dest


def move(sources: list[Path], dest: Path) -> list[tuple[str, str]]:
    from incanta.safety import undo

    if len(sources) > 1 and not dest.is_dir():
        raise CommandError(f"{dest} is not a folder.")
    pairs = []
    for s in sources:
        check_writable(s, "move")
        target = _dest_for(s, dest)
        check_writable(target, "write")
        shutil.move(str(s), str(target))
        pairs.append((str(s), str(target)))
    if pairs:
        undo.record("move", f"move {', '.join(Path(a).name for a, _ in pairs[:3])} to {dest.name}", pairs=pairs)
    return pairs


def rename(path: Path, new_name: str) -> str:
    from incanta.safety import undo

    if "/" in new_name:
        raise CommandError("A new name can't contain '/'; use move instead.")
    check_writable(path, "rename")
    if path.suffix and not Path(new_name).suffix:
        new_name += path.suffix
    target = path.with_name(new_name)
    if target.exists():
        raise CommandError(f"{target.name} already exists.")
    os.rename(path, target)
    undo.record("move", f"rename {path.name} to {target.name}", pairs=[(str(path), str(target))])
    return str(target)


def copy(sources: list[Path], dest: Path) -> list[str]:
    from incanta.safety import undo

    created = []
    for s in sources:
        target = _dest_for(s, dest)
        check_writable(target, "write")
        if s.is_dir():
            shutil.copytree(s, target, symlinks=True)
        else:
            shutil.copy2(s, target)
        created.append(str(target))
    if created:
        undo.record("copy", f"copy {', '.join(Path(c).name for c in created[:3])} to {dest.name}", created=created)
    return created


def delete(paths: list[Path], permanent: bool = False) -> list[str]:
    for p in paths:
        check_writable(p, "delete")
        if not os.path.lexists(p):
            raise CommandError(f"{p} doesn't exist.")
    if not permanent:
        from incanta.safety import trash

        return [i.original for i in trash.trash([str(p) for p in paths])]
    done = []
    for p in paths:
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p)
        else:
            p.unlink()
        done.append(str(p))
    return done


def make_dir(path: Path) -> bool:
    check_writable(path, "create")
    if path.exists():
        return False
    from incanta.safety import undo

    path.mkdir(parents=True)
    undo.record("mkdir", f"create folder {path.name}", path=str(path))
    return True


def dir_size(path: Path, timeout: float = 15) -> int:
    p = _util.run(["du", "-sb", "--", str(path)], timeout=timeout)
    try:
        return int(p.out.split()[0])
    except (IndexError, ValueError):
        return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


# ---------------------------------------------------------------------------
# Archives
# ---------------------------------------------------------------------------

def archive(sources: list[Path], dest: Path, fmt: str = "zip") -> str:
    from incanta.safety import undo

    fmt = fmt.lower().lstrip(".")
    ext = {"zip": ".zip", "tar": ".tar", "tar.gz": ".tar.gz", "tgz": ".tar.gz", "tar.xz": ".tar.xz",
           "tar.zst": ".tar.zst", "7z": ".7z"}.get(fmt)
    if ext is None:
        raise CommandError(f"Unsupported archive format {fmt}. Use zip, tar.gz, tar.xz or 7z.")
    if not str(dest).endswith(ext):
        dest = dest.with_name(dest.name + ext)
    check_writable(dest, "write")
    if dest.exists():
        raise CommandError(f"{dest.name} already exists.")
    if ext == ".zip":
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
            for s in sources:
                if s.is_dir():
                    for f in s.rglob("*"):
                        zf.write(f, f.relative_to(s.parent))
                else:
                    zf.write(s, s.name)
    elif ext == ".7z":
        _util.need("7z")
        _util.check(["7z", "a", str(dest), *map(str, sources)], timeout=600)
    elif ext == ".tar.zst":
        _util.check(["tar", "--zstd", "-cf", str(dest), "-C", str(sources[0].parent),
                     *[s.name for s in sources]], timeout=600)
    else:
        mode = {".tar": "w", ".tar.gz": "w:gz", ".tar.xz": "w:xz"}[ext]
        with tarfile.open(dest, mode) as tf:
            for s in sources:
                tf.add(s, arcname=s.name)
    undo.record("copy", f"create archive {dest.name}", created=[str(dest)])
    return str(dest)


def extract(src: Path, dest: Path | None = None) -> str:
    from incanta.safety import undo

    name = src.name
    stem = re.sub(r"(\.tar)?\.(zip|tar|gz|tgz|xz|bz2|zst|7z|rar)$", "", name, flags=re.I) or name
    dest = dest or src.parent / stem
    check_writable(dest, "write")
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        dest = dest.with_name(dest.name + "-extracted")
    dest.mkdir(parents=True, exist_ok=True)
    lower = name.lower()
    if lower.endswith(".zip"):
        with zipfile.ZipFile(src) as zf:
            for m in zf.namelist():
                if m.startswith("/") or ".." in Path(m).parts:
                    raise CommandError(f"{name} contains an unsafe path ({m}); not extracting.")
            zf.extractall(dest)
    elif re.search(r"\.(tar|tgz|tar\.(gz|xz|bz2))$", lower):
        with tarfile.open(src) as tf:
            tf.extractall(dest, filter="data")
    else:
        tool = _util.which("7z") or _util.which("bsdtar") or _util.which("unar")
        if not tool:
            raise CommandError(f"I need 7z, bsdtar or unar to extract {name}.")
        if tool.endswith("bsdtar"):
            _util.check([tool, "-xf", str(src), "-C", str(dest)], timeout=600)
        elif tool.endswith("unar"):
            _util.check([tool, "-o", str(dest), str(src)], timeout=600)
        else:
            _util.check([tool, "x", f"-o{dest}", "-y", str(src)], timeout=600)
    undo.record("copy", f"extract {name}", created=[str(dest)])
    return str(dest)
