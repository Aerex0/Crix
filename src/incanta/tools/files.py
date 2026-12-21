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


_LOCATION_FIELD = ("location", "path", "address")


async def _file_manager_window(ctx: ToolContext) -> Any:
    """The file manager window to navigate: the focused one, else the one the user named. None if none."""
    from incanta.desktop import get_desktop

    def lookup() -> Any:
        desktop = get_desktop()
        active = desktop.active_window()
        if active is not None and F.is_file_manager(active.app_id):
            return active
        scope = ctx.state.get("app_scope")
        if scope is not None and scope.is_file_manager:
            return next((w for w in desktop.list_windows() if w.app_id == scope.app_id), None)
        return None

    try:
        return await _t(lookup)
    except Exception:  # noqa: BLE001 - no window list on this desktop: fall back to xdg-open
        return None


async def _navigate_file_manager(ctx: ToolContext, window: Any, folder: Path) -> ToolResult | None:
    """Show ``folder`` in the open file manager window, or None to let the caller open a new window.

    Every step is a registered tool call, so mode, consent and the safety gate
    apply as for any other input. Prefers setting a location field through the
    element table; otherwise Ctrl+L, the path, Enter.
    """
    from incanta.core.tools import REGISTRY
    from incanta.perception import elements as el_mod

    registry = ctx.state.get("tool_registry") or REGISTRY
    path = str(folder)
    if not window.focused:
        res = await registry.call("focus_window", {"query": window.app_id}, ctx)
        if not res.ok:
            return None
    table = await el_mod.snapshot(ctx, "focused")
    field = next((e for e in table.elements if e.editable and any(w in (e.name or "").lower() for w in _LOCATION_FIELD)),
                 None) if table.ok else None
    if field is not None:
        res = await registry.call("type_into_element", {"element": field.id, "text": path, "submit": True}, ctx)
    else:
        res = await registry.call("press_keys", {"keys": "ctrl+l"}, ctx)
        if res.ok:
            res = await registry.call("type_text", {"text": path, "submit": True}, ctx)
    if not res.ok:
        return ToolResult(ok=False, output=res.output)
    return ToolResult(ok=True, output=f"Opened {folder.name or path} in the {window.app_id.rsplit('.', 1)[-1].title()} window.",
                      data={"path": path, "window": window.app_id})


@tool(risk=Risk.LOW, category="files")
@_friendly
async def open_file(ctx: ToolContext, target: str) -> ToolResult:
    """Open a file or folder in its default app. Accepts a path or a fuzzy name. A folder opens in the file manager window already showing, instead of a new window."""
    p = await _t(F.resolve, target)
    if await _t(p.is_dir):
        window = await _file_manager_window(ctx)
        if window is not None:
            done = await _navigate_file_manager(ctx, window, p)
            if done is not None:
                return done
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
