"""safety.shell.run / jobs / trash / undo (uses real bash for harmless commands)."""

import asyncio
import os

import pytest

from incanta.core.context import ToolContext
from incanta.core.tools import PermissionDenied, Risk
from incanta.safety import shell, trash, undo


async def test_safe_command_runs_without_asking(ctx, asker):
    r = await shell.run("echo hello", ctx)
    assert r.ok and r.output == "hello"
    assert asker.prompts == []


async def test_medium_asks_with_reason(ctx, asker, tmp_path):
    target = tmp_path / "out.txt"
    r = await shell.run(f"echo hi > {target}", ctx)
    assert r.ok and target.read_text() == "hi\n"
    prompt, risk = asker.prompts[0]
    assert risk == Risk.MEDIUM and "redirects output" in prompt


async def test_declined_raises(tmp_path):
    async def no(p, r):
        return False

    ctx = ToolContext(confirm_fn=no, origin="test")
    with pytest.raises(PermissionDenied):
        await shell.run(f"touch {tmp_path}/x; echo hi > {tmp_path}/y", ctx)
    assert not (tmp_path / "y").exists()


async def test_dry_run_does_nothing(tmp_path, asker):
    ctx = ToolContext(confirm_fn=asker, dry_run=True, origin="test")
    r = await shell.run(f"echo hi > {tmp_path}/z", ctx)
    assert "dry-run" in str(r) and not (tmp_path / "z").exists()


async def test_failure_exit_code(ctx):
    r = await shell.run("ls /definitely/not/here", ctx)
    assert not r.ok and r.rc != 0 and "failed" in str(r)


async def test_long_output_truncated_head_and_tail(ctx):
    r = await shell.run("seq 1 20000", ctx)
    assert r.ok
    assert r.output.startswith("1\n2\n")
    assert r.output.rstrip().endswith("20000")
    assert "omitted" in r.output
    assert len(r.output) < 6000


async def test_timeout_becomes_background_job(ctx, monkeypatch):
    events = []
    from incanta.core.events import BUS

    unsub = BUS.subscribe(lambda ev: events.append(ev), {"notify", "job_finished"})
    try:
        r = await shell.run("sleep 0.6; echo finished", ctx, timeout=0.1)
        assert r.running and r.job_id
        job = shell.JOBS.get(r.job_id)
        await asyncio.wait_for(job.done.wait(), 5)
        assert job.rc == 0 and "finished" in job.output()
        await asyncio.sleep(0)
        assert any(e.kind == "notify" for e in events)
    finally:
        unsub()


async def test_timeout_without_background_kills(ctx):
    r = await shell.run("sleep 5", ctx, timeout=0.2, background=False)
    assert not r.ok and "Timed out" in str(r)


async def test_stop_job(ctx):
    r = await shell.run("sleep 30", ctx, timeout=0.1)
    job = await shell.JOBS.stop(r.job_id)
    assert not job.running and job.stopped


async def test_rm_is_rewritten_to_trash(ctx, asker, home):
    f = home / "doc.txt"
    f.write_text("x")
    d = home / "dir"
    (d / "sub").mkdir(parents=True)
    r = await shell.run(f"rm -rf {f} {d}", ctx)
    assert r.ok and "trash" in str(r)
    assert not f.exists() and not d.exists()
    assert asker.prompts[0][1] == Risk.MEDIUM and "trash" in asker.prompts[0][0]
    items = trash.list_trash()
    assert {os.path.basename(i.original) for i in items} == {"doc.txt", "dir"}
    msg = undo.undo_last()
    assert "Restored 2" in msg
    assert f.read_text() == "x" and (d / "sub").is_dir()


async def test_rm_glob_rewritten(ctx, home):
    for n in ("a.log", "b.log"):
        (home / n).write_text(n)
    r = await shell.run("rm *.log", ctx, cwd=str(home))
    assert r.trashed and not list(home.glob("*.log"))


async def test_rm_outside_home_not_rewritten(ctx, asker, home):
    plan = shell._rm_trash_plan("rm -rf /etc/hosts", None)
    assert plan is None
    assert shell._rm_trash_plan("rm -rf ~", None) is None
    assert shell._rm_trash_plan(f"rm {home}/x; ls", None) is None
    assert shell._rm_trash_plan(f"sudo rm {home}/x", None) is None


def test_rm_dir_without_r_not_rewritten(home):
    (home / "d").mkdir()
    assert shell._rm_trash_plan(f"rm {home}/d", None) is None


def test_sudo_rewrite_askpass(monkeypatch):
    env = {"SUDO_ASKPASS": "/usr/bin/true", "PATH": "/usr/bin"}
    assert shell.rewrite_privileged("sudo pacman -S x", env) == "sudo -A pacman -S x"
    assert shell.rewrite_privileged("ls && sudo rm x", env) == "ls && sudo -A rm x"
    assert shell.rewrite_privileged("sudo -A ls", env) == "sudo -A ls"
    assert shell.rewrite_privileged("echo pseudo", env) == "echo pseudo"


def test_sudo_rewrite_pkexec_fallback(monkeypatch):
    import shutil

    monkeypatch.setattr(shutil, "which", lambda n, path=None: "/usr/bin/pkexec" if n == "pkexec" else None)
    assert shell.rewrite_privileged("sudo -E pacman -S x", {"PATH": "/usr/bin"}) == "pkexec pacman -S x"


def test_sudo_no_helper_refuses(monkeypatch):
    import shutil

    monkeypatch.setattr(shutil, "which", lambda n, path=None: None)
    with pytest.raises(PermissionDenied):
        shell.rewrite_privileged("sudo ls", {"PATH": "/usr/bin"})


async def test_sudo_requires_high(asker):
    ctx = ToolContext(confirm_fn=asker, origin="test", mode="trusted", dry_run=True)
    await shell.run("sudo true", ctx)
    assert asker.prompts and asker.prompts[0][1] == Risk.HIGH


def test_format_output_short():
    assert shell.format_output(["a", "b"], [], 2) == "a\nb"


def test_login_env_has_user_bins(home):
    env = shell.login_env()
    assert f"{home}/.local/bin" in env["PATH"].split(":")
    assert env["PAGER"] == "cat"
    assert "VIRTUAL_ENV" not in env


# ---------------------------------------------------------------------------
# trash + undo
# ---------------------------------------------------------------------------

def test_trash_spec_layout(home):
    f = home / "report final.pdf"
    f.write_text("pdf")
    [item] = trash.trash([str(f)])
    t = home / ".local/share/Trash"
    assert (t / "files" / "report final.pdf").exists()
    info = (t / "info" / "report final.pdf.trashinfo").read_text()
    assert info.startswith("[Trash Info]\n")
    assert "Path=" + str(f).replace(" ", "%20") in info
    assert "DeletionDate=" in info


def test_trash_name_collision(home):
    for _ in range(3):
        f = home / "a.txt"
        f.write_text("x")
        trash.trash([str(f)], record=False)
    names = sorted(p.name for p in (home / ".local/share/Trash/files").iterdir())
    assert names == ["a.2.txt", "a.3.txt", "a.txt"]


def test_restore_when_original_taken(home):
    f = home / "a.txt"
    f.write_text("old")
    [item] = trash.trash([str(f)], record=False)
    f.write_text("new")
    restored = trash.restore(item)
    assert restored.endswith("a (restored).txt")
    assert f.read_text() == "new"


def test_trash_refuses_home(home):
    with pytest.raises(OSError):
        trash.trash([str(home)])


def test_undo_move_and_list(home):
    a, b = home / "a.txt", home / "b.txt"
    a.write_text("x")
    a.rename(b)
    undo.record("move", "rename a to b", pairs=[(str(a), str(b))])
    assert undo.list_entries()[0]["description"] == "rename a to b"
    assert "Moved 1" in undo.undo_last()
    assert a.exists() and not b.exists()
    assert undo.undo_last() == "There's nothing to undo."


def test_undo_write_restores_backup(home):
    f = home / "n.txt"
    f.write_text("v1")
    backup = undo.backup_file(f)
    f.write_text("v2")
    undo.record("write", "write n.txt", path=str(f), backup=backup)
    undo.undo_last()
    assert f.read_text() == "v1"


def test_undo_custom_handler():
    seen = {}
    undo.register("test-kind", lambda data: seen.setdefault("v", data["v"]) and "ok")
    undo.record("test-kind", "thing", v=5)
    assert "ok" in undo.undo_last()
    assert seen["v"] == 5


def test_undo_cli(home, capsys):
    f = home / "x.txt"
    f.write_text("x")
    trash.trash([str(f)])
    assert undo.main(["--list"]) == 0
    assert "trash x.txt" in capsys.readouterr().out
    assert undo.main([]) == 0
    assert f.exists()
