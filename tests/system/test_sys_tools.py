"""Tools via REGISTRY.call: names, schemas, confirmation behaviour."""

import pytest

import incanta.tools.files  # noqa: F401
import incanta.tools.shell  # noqa: F401
import incanta.tools.system  # noqa: F401
from incanta.core.context import ToolContext
from incanta.core.tools import REGISTRY, Risk
from incanta.system import _util, processes

ROUTER_NAMES = ["set_volume", "change_volume", "mute", "media_control", "set_brightness", "change_brightness",
                "get_battery", "shutdown", "reboot", "suspend", "run_command", "list_jobs", "job_output",
                "stop_job", "system_health", "undo_last", "find_files", "delete_file"]


@pytest.mark.parametrize("name", ROUTER_NAMES)
def test_registered(name):
    spec = REGISTRY.get(name)
    assert spec is not None and spec.description
    assert len(spec.description) < 500


def test_no_lock_screen_duplicate():
    spec = REGISTRY.get("lock_screen")
    assert spec is None or spec.category != "power"


def test_schemas():
    assert REGISTRY.get("set_volume").parameters["required"] == ["percent"]
    assert REGISTRY.get("media_control").parameters["properties"]["action"]["enum"][:2] == ["play", "pause"]
    assert "on" not in REGISTRY.get("mute").parameters.get("required", [])
    assert REGISTRY.get("shutdown").risk == Risk.HIGH


async def test_set_volume_tool(fake, ctx, asker):
    fake.table["wpctl get-volume"] = "Volume: 0.20\n"
    r = await REGISTRY.call("set_volume", {"percent": 40}, ctx)
    assert r.ok and r.output == "Volume set to 40%." and asker.prompts == []


async def test_shutdown_asks_and_respects_no(fake):
    async def no(p, r):
        return False

    ctx = ToolContext(confirm_fn=no, origin="test")
    r = await REGISTRY.call("shutdown", {}, ctx)
    assert not r.ok and "Cancelled" in r.output
    assert not any(c[:1] == ["systemctl"] for c in fake.calls)


async def test_wifi_off_asks_medium(fake, ctx, asker):
    r = await REGISTRY.call("wifi", {"on": False}, ctx)
    assert r.ok
    assert asker.prompts[0][1] == Risk.MEDIUM and "internet" in asker.prompts[0][0]
    assert ["nmcli", "radio", "wifi", "off"] in fake.calls


async def test_kill_process_exact_pids(monkeypatch, ctx, asker):
    monkeypatch.setattr(processes, "plan_kill", lambda n: ("chrome", [11, 12]))
    monkeypatch.setattr(processes, "kill", lambda pids, force=False: (pids, []))
    r = await REGISTRY.call("kill_process", {"name": "chrome"}, ctx)
    assert r.ok and "Closed chrome" in r.output
    prompt, risk = asker.prompts[0]
    assert risk == Risk.HIGH and "11, 12" in prompt


async def test_kill_protected_errors(monkeypatch, ctx, asker):
    monkeypatch.setattr(processes, "find", lambda n: [type("P", (), {"pid": 5, "info": {"name": "Hyprland"}})()])
    r = await REGISTRY.call("kill_process", {"name": "hyprland"}, ctx)
    assert not r.ok and "won't kill" in r.output and asker.prompts == []


async def test_install_package_aur_needs_high(fake, monkeypatch, ctx, asker):
    from incanta.safety import shell

    monkeypatch.setattr(_util, "which", lambda n: f"/usr/bin/{n}" if n in {"pacman", "paru"} else None)
    fake.table["pacman -Q"] = (1, "")
    fake.table["pacman -Si"] = (1, "")
    fake.table["paru -Si --aur"] = "Name: spotify"
    ran = []

    async def fake_exec(cmd, **kw):
        ran.append(cmd)
        return shell.ShellResult(ok=True, rc=0)

    monkeypatch.setattr(shell, "execute", fake_exec)
    r = await REGISTRY.call("install_package", {"names": ["spotify"]}, ctx)
    assert r.ok, r.output
    assert asker.prompts[0][1] == Risk.HIGH and "AUR" in asker.prompts[0][0]
    assert ran == ["paru -S --needed --noconfirm --sudoflags -A spotify"]


async def test_install_already_installed(fake, monkeypatch, ctx, asker):
    monkeypatch.setattr(_util, "which", lambda n: f"/usr/bin/{n}" if n == "pacman" else None)
    fake.table["pacman -Q"] = "htop 3.3"
    r = await REGISTRY.call("install_package", {"names": ["htop"]}, ctx)
    assert "already installed" in r.output and asker.prompts == []


async def test_update_system_shows_count(fake, monkeypatch, ctx, asker):
    from incanta.safety import shell

    monkeypatch.setattr(_util, "which", lambda n: f"/usr/bin/{n}" if n in {"pacman", "checkupdates"} else None)
    fake.table["checkupdates"] = "a 1 -> 2\nb 1 -> 2\nc 1 -> 2\n"

    async def fake_exec(cmd, **kw):
        return shell.ShellResult(ok=True, running=True, job_id=7)

    monkeypatch.setattr(shell, "execute", fake_exec)
    r = await REGISTRY.call("update_system", {}, ctx)
    assert "update 3 packages" in asker.prompts[0][0] and asker.prompts[0][1] == Risk.HIGH
    assert "job 7" in r.output


async def test_run_command_tool(ctx, asker):
    r = await REGISTRY.call("run_command", {"command": "echo hi"}, ctx)
    assert r.ok and "hi" in r.output and r.data["risk"] == "SAFE"
    r = await REGISTRY.call("check_command_risk", {"command": "rm -rf ~"}, ctx)
    assert r.output.startswith("High risk")


async def test_run_command_declined():
    async def no(p, r):
        return False

    ctx = ToolContext(confirm_fn=no, origin="test")
    r = await REGISTRY.call("run_command", {"command": "pacman -S cowsay"}, ctx)
    assert not r.ok and r.output.startswith("Cancelled")


async def test_jobs_tools(ctx):
    r = await REGISTRY.call("run_command", {"command": "sleep 0.3; echo done", "timeout": 0}, ctx)
    jid = r.data["job_id"] if r.data["running"] else None
    if jid:
        out = await REGISTRY.call("job_output", {"job_id": jid, "wait_seconds": 5}, ctx)
        assert "finished" in out.output and "done" in out.output
    lst = await REGISTRY.call("list_jobs", {}, ctx)
    assert lst.ok


async def test_delete_file_trash_then_undo(home, ctx, asker):
    f = home / "x.txt"
    f.write_text("1")
    r = await REGISTRY.call("delete_file", {"targets": [str(f)]}, ctx)
    assert r.ok and "trash" in r.output and not f.exists()
    assert asker.prompts[-1][1] == Risk.MEDIUM
    r = await REGISTRY.call("undo_last", {}, ctx)
    assert r.ok and f.exists()


async def test_delete_permanent_is_high(home, ctx, asker):
    f = home / "y.txt"
    f.write_text("1")
    await REGISTRY.call("delete_file", {"targets": [str(f)], "permanent": True}, ctx)
    assert asker.prompts[-1][1] == Risk.HIGH and "PERMANENTLY" in asker.prompts[-1][0]
    assert not f.exists()


async def test_read_secret_needs_high(home, ctx, asker):
    (home / ".ssh").mkdir()
    key = home / ".ssh/id_ed25519"
    key.write_text("PRIVATE")
    r = await REGISTRY.call("read_file", {"target": str(key)}, ctx)
    assert asker.prompts[0][1] == Risk.HIGH and r.output == "PRIVATE"


async def test_write_file_refuses_system(ctx):
    r = await REGISTRY.call("write_file", {"path": "/etc/hosts", "content": "x"}, ctx)
    assert not r.ok and "system file" in r.output


async def test_system_health_tool(monkeypatch, ctx):
    from incanta.system import sysinfo

    monkeypatch.setattr(sysinfo, "diagnose", lambda: {"summary": "Your system looks healthy.", "issues": [], "details": {}})
    r = await REGISTRY.call("system_health", {}, ctx)
    assert r.output == "Your system looks healthy."


async def test_dry_run_blocks_side_effects(fake, asker):
    ctx = ToolContext(confirm_fn=asker, dry_run=True, origin="test")
    r = await REGISTRY.call("set_brightness", {"percent": 10}, ctx)
    assert "dry-run" in r.output and not fake.calls
