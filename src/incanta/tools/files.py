"""File tools: find, open, read, write, move/copy/rename (undoable), trash-first delete, archives."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Literal

from incanta.core.tools import Risk, ToolContext, ToolResult, tool
from incanta.system import files as F
from incanta.system._util import CommandError, human_bytes, user_path


async def _t(fn: Any, *a: Any, **kw: Any) -> Any:
    return await asyncio.to_thread(fn, *a, **kw)


def _home_rel(p: str | Path) -> str:
    s = str(p)
    home = str(Path.home())
    return "~" + s[len(home):] if s.startswith(home) else s


def _friendly(fn):
    """Turn expected, user-facing failures (CommandError) into a clean spoken result."""
    import functools

    @functools.wraps(fn)
    async def wrapper(*a, **kw):
        try:
            return await fn(*a, **kw)
        except CommandError as e:
            return ToolResult(ok=False, output=str(e))

    return wrapper


@tool(risk=Risk.SAFE, category="files")
@_friendly
async def find_files(query: str = "", modified: str | None = None, kind: str | None = None,
                     folder: str | None = None, limit: int = 8) -> ToolResult:
    """Find files by approximate name, type and when they changed, newest first.

    Args:
        query: Words from the name, e.g. "tax invoice". May include a type word like "pdf".
        modified: today, yesterday, "3 days", "2 hours", this week, recent...
        kind: pdf, image, video, audio, document, spreadsheet, archive, code, or an extension.
        folder: Limit to a folder, e.g. "downloads" or "~/Projects".
    """
    hits = await _t(F.find_files, query, folder, kind, modified, limit)
    if not hits:
        return ToolResult(ok=True, output="I didn't find any matching files.", data=[])
    first = hits[0]
    txt = f"Found {len(hits)} file{'s' * (len(hits) != 1)}. Best match: {first['name']} in " \
          f"{_home_rel(Path(first['path']).parent)}, changed {first['age']}."
    for h in hits:
        h["path_display"] = _home_rel(h["path"])
    return ToolResult(ok=True, output=txt, data=hits)


@tool(risk=Risk.LOW, category="files")
@_friendly
async def open_file(target: str) -> ToolResult:
    """Open a file or folder in its default app. Accepts a path or a fuzzy name."""
    p = await _t(F.resolve, target)
    await _t(F.open_path, p)
    return ToolResult(ok=True, output=f"Opening {p.name}.", data={"path": str(p)})


@tool(risk=Risk.LOW, category="files")
@_friendly
async def reveal_file(target: str) -> ToolResult:
    """Show a file in the file manager."""
    p = await _t(F.resolve, target)
    await _t(F.reveal, p)
    return ToolResult(ok=True, output=f"Showing {p.name} in the file manager.", data={"path": str(p)})


@tool(risk=Risk.SAFE, category="files")
@_friendly
async def read_file(ctx: ToolContext, target: str, max_chars: int = 6000) -> ToolResult:
    """Read a text file (or list a folder). Long files are shortened to head and tail."""
    p = await _t(F.resolve, target)
    if F.is_sensitive(p):
        await ctx.require(Risk.HIGH, f"read {_home_rel(p)}, which looks like a secret (keys/passwords); "
                                     "its contents would be sent to the AI model", tool="read_file")
    text, truncated = await _t(F.read_text, p, max_chars)
    return ToolResult(ok=True, output=text, data={"path": str(p), "truncated": truncated})


@tool(risk=Risk.LOW, category="files")
@_friendly
async def write_file(ctx: ToolContext, path: str, content: str, append: bool = False) -> ToolResult:
    """Write (or append) text to a file. Overwrites are undoable.

    Args:
        path: File path, e.g. "~/notes/todo.md" or "documents/plan.txt".
        content: Text to write.
        append: Add to the end instead of replacing.
    """
    p = user_path(path)
    F.check_writable(p, "write")
    verb = "append to" if append else ("overwrite" if p.exists() else "create")
    await ctx.require(Risk.MEDIUM, f"{verb} {_home_rel(p)} ({len(content)} characters)", tool="write_file")
    r = await _t(F.write_text, p, content, append)
    return ToolResult(ok=True, output=f"{'Appended to' if append else 'Saved'} {p.name}.", data=r)


@tool(risk=Risk.LOW, category="files")
@_friendly
async def move_file(ctx: ToolContext, sources: list[str], destination: str) -> ToolResult:
    """Move files or folders into a folder (or to a new path). Undoable."""
    srcs = [await _t(F.resolve, s) for s in sources]
    dest = user_path(destination)
    await ctx.require(Risk.MEDIUM, f"move {', '.join(_home_rel(s) for s in srcs)} to {_home_rel(dest)}", tool="move_file")
    pairs = await _t(F.move, srcs, dest)
    return ToolResult(ok=True, output=f"Moved {len(pairs)} item{'s' * (len(pairs) != 1)} to {dest.name}.",
                      data={"moved": pairs})


@tool(risk=Risk.LOW, category="files")
@_friendly
async def copy_file(ctx: ToolContext, sources: list[str], destination: str) -> ToolResult:
    """Copy files or folders. Undoable."""
    srcs = [await _t(F.resolve, s) for s in sources]
    dest = user_path(destination)
    await ctx.require(Risk.MEDIUM, f"copy {', '.join(_home_rel(s) for s in srcs)} to {_home_rel(dest)}", tool="copy_file")
    created = await _t(F.copy, srcs, dest)
    return ToolResult(ok=True, output=f"Copied {len(created)} item{'s' * (len(created) != 1)}.", data={"created": created})


@tool(risk=Risk.LOW, category="files")
@_friendly
async def rename_file(ctx: ToolContext, target: str, new_name: str) -> ToolResult:
    """Rename a file or folder (keeps the extension if you omit it). Undoable."""
    p = await _t(F.resolve, target)
    await ctx.require(Risk.MEDIUM, f"rename {_home_rel(p)} to {new_name}", tool="rename_file")
    new = await _t(F.rename, p, new_name)
    return ToolResult(ok=True, output=f"Renamed to {Path(new).name}.", data={"path": new})


@tool(risk=Risk.LOW, category="files")
@_friendly
async def delete_file(ctx: ToolContext, targets: list[str], permanent: bool = False) -> ToolResult:
    """Delete files or folders: moved to the trash (undoable) unless permanent=true.

    Args:
        targets: Paths or exact file names.
        permanent: Erase for good instead of trashing. Only when the user explicitly says so.
    """
    paths = [user_path(t) if user_path(t).exists() else await _t(F.resolve, t) for t in targets]
    for p in paths:
        F.check_writable(p, "delete")
    names = ", ".join(_home_rel(p) for p in paths)
    if permanent:
        await ctx.require(Risk.HIGH, f"PERMANENTLY delete {names} (cannot be undone)", tool="delete_file")
    else:
        await ctx.require(Risk.MEDIUM, f"move {names} to the trash", tool="delete_file")
    done = await _t(F.delete, paths, permanent)
    n = len(done)
    if permanent:
        return ToolResult(ok=True, output=f"Permanently deleted {n} item{'s' * (n != 1)}.", data={"deleted": done})
    return ToolResult(ok=True, output=f"Moved {n} item{'s' * (n != 1)} to the trash. Say 'undo' to restore.",
                      data={"trashed": done})


@tool(risk=Risk.LOW, category="files")
@_friendly
async def make_folder(path: str) -> ToolResult:
    """Create a folder (and any missing parents)."""
    p = user_path(path)
    created = await _t(F.make_dir, p)
    return ToolResult(ok=True, output=f"Created {p.name}." if created else f"{p.name} already exists.",
                      data={"path": str(p)})


@tool(risk=Risk.LOW, category="files")
@_friendly
async def archive_files(ctx: ToolContext, sources: list[str], destination: str,
                        format: Literal["zip", "tar.gz", "tar.xz", "tar.zst", "7z"] = "zip") -> ToolResult:
    """Compress files/folders into an archive."""
    srcs = [await _t(F.resolve, s) for s in sources]
    dest = user_path(destination)
    await ctx.require(Risk.MEDIUM, f"create {format} archive {_home_rel(dest)} from {len(srcs)} item(s)", tool="archive_files")
    out = await _t(F.archive, srcs, dest, format)
    size = Path(out).stat().st_size
    return ToolResult(ok=True, output=f"Created {Path(out).name} ({human_bytes(size)}).", data={"path": out})


@tool(risk=Risk.LOW, category="files")
@_friendly
async def extract_archive(ctx: ToolContext, target: str, destination: str | None = None) -> ToolResult:
    """Extract a zip/tar/7z/rar archive (into a folder next to it by default)."""
    src = await _t(F.resolve, target)
    dest = user_path(destination) if destination else None
    await ctx.require(Risk.MEDIUM, f"extract {_home_rel(src)}" + (f" into {_home_rel(dest)}" if dest else ""),
                      tool="extract_archive")
    out = await _t(F.extract, src, dest)
    return ToolResult(ok=True, output=f"Extracted to {_home_rel(out)}.", data={"path": out})


@tool(risk=Risk.SAFE, category="files")
@_friendly
async def folder_size(target: str) -> ToolResult:
    """How much space a file or folder uses."""
    p = await _t(F.resolve, target)
    if p.is_file():
        size = p.stat().st_size
    else:
        size = await _t(F.dir_size, p)
    return ToolResult(ok=True, output=f"{p.name} uses {human_bytes(size)}.", data={"path": str(p), "bytes": size})


__all__ = ["CommandError"]
