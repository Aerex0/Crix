"""Guarded shell tools: run commands with risk classification, background jobs, health check."""

from __future__ import annotations

import asyncio

from incanta.core.tools import Risk, ToolContext, ToolResult, tool
from incanta.safety import shell
from incanta.system._util import CommandError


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


@tool(risk=Risk.LOW, category="shell")
@_friendly
async def run_command(ctx: ToolContext, command: str, timeout: int = 30, cwd: str | None = None) -> ToolResult:
    """Run a bash command. Read-only commands run immediately; risky ones are confirmed
    with the reason. `rm` of your files goes to the trash. Commands still running after
    `timeout` seconds become background jobs and announce when they finish. Use sudo
    only when needed (a password popup appears; never ask for passwords).

    Args:
        command: The exact bash command.
        timeout: Seconds to wait before moving it to the background.
        cwd: Working directory (default: current).
    """
    res = await shell.run(command, ctx, timeout=timeout, cwd=cwd)
    return ToolResult(ok=res.ok, output=str(res), data=res.to_dict())


@tool(risk=Risk.SAFE, category="shell")
@_friendly
async def check_command_risk(command: str) -> ToolResult:
    """Explain how risky a shell command is without running it."""
    a = shell.classify(command)
    return ToolResult(ok=True, output=f"{a.risk.name.title()} risk" + (": " + "; ".join(a.reasons) if a.reasons else ", read-only."),
                      data={"risk": a.risk.name, "reasons": a.reasons, "needs_sudo": a.needs_sudo,
                            "paths": a.destructive_paths})


@tool(risk=Risk.SAFE, category="shell")
@_friendly
async def list_jobs() -> ToolResult:
    """Background commands (builds, installs, downloads) and their status."""
    jobs = shell.JOBS.all()
    if not jobs:
        return ToolResult(ok=True, output="No background jobs.", data=[])
    parts = []
    for j in jobs[-8:]:
        d = j.describe()
        st = "running" if d["running"] else ("done" if d["rc"] == 0 else f"failed (exit {d['rc']})")
        parts.append(f"job {d['id']} {d['label']}: {st}, {d['elapsed']:.0f}s")
    return ToolResult(ok=True, output="; ".join(parts) + ".", data=[j.describe() for j in jobs])


@tool(risk=Risk.SAFE, category="shell")
@_friendly
async def job_output(job_id: int, wait_seconds: int = 0) -> ToolResult:
    """Show a background job's output so far. wait_seconds > 0 waits for it to finish first."""
    job = shell.JOBS.get(job_id)
    if job is None:
        return ToolResult(ok=False, output=f"There's no job {job_id}.")
    if wait_seconds > 0 and job.running:
        try:
            await asyncio.wait_for(asyncio.shield(job.done.wait()), wait_seconds)
        except asyncio.TimeoutError:
            pass
    d = job.describe()
    st = "still running" if d["running"] else ("finished" if d["rc"] == 0 else f"failed with exit code {d['rc']}")
    return ToolResult(ok=True, output=f"Job {job_id} {st}.\n{job.output(3000)}".strip(), data=d)


@tool(risk=Risk.LOW, category="shell")
@_friendly
async def stop_job(job_id: int) -> ToolResult:
    """Stop a running background job."""
    job = await shell.JOBS.stop(job_id)
    if job is None:
        return ToolResult(ok=False, output=f"There's no job {job_id}.")
    return ToolResult(ok=True, output=f"Stopped job {job_id} ({job.label}).", data=job.describe())


@tool(risk=Risk.SAFE, category="system")
@_friendly
async def system_health() -> ToolResult:
    """Diagnose why the computer is slow or unhealthy: CPU/memory hogs, swap, full disks,
    heat/throttling, failed services and recent errors. Speak the summary."""
    from incanta.system import sysinfo

    r = await asyncio.to_thread(sysinfo.diagnose)
    return ToolResult(ok=True, output=r["summary"], data=r)
