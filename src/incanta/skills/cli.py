"""``incanta skills|macros|routines`` command line.

    incanta skills list | show NAME | new NAME | edit NAME | run NAME [key=value ...] | path
    incanta macros list | show NAME | play NAME | delete NAME
    incanta routines list | add NAME "SCHEDULE" "PROMPT" | remove NAME | test "SCHEDULE"

``main(argv)`` accepts argv with or without the group name first
(``["skills", "list"]`` or ``["list"]`` → skills).
"""

from __future__ import annotations

import asyncio
import os
import shlex
import subprocess
import sys
from datetime import datetime

GROUPS = ("skills", "macros", "routines")


def _print(s: str = "") -> None:
    print(s)


async def _terminal_confirm(prompt: str, risk: int) -> bool:
    ans = await asyncio.to_thread(input, f"Allow? {prompt} [y/N] ")
    return ans.strip().lower() in {"y", "yes"}


async def _say(text: str) -> None:
    print(f"  ... {text}")


def _ctx():
    from incanta.core.context import ToolContext

    return ToolContext.from_config(confirm_fn=_terminal_confirm, say_fn=_say, origin="text")


async def _run_agent(text: str) -> int:
    from incanta.tools import load_all

    load_all()
    try:
        from incanta.brain.agent import IncantaAgent
    except ImportError:
        print("The agent is not available in this build; here is the plan instead:\n")
        print(text)
        return 1
    agent = IncantaAgent(_ctx())
    async for chunk in agent.run_turn(text):
        print(chunk, end="", flush=True)
    print()
    return 0


def _parse_kv(items: list[str]) -> dict[str, str]:
    out = {}
    for it in items:
        if "=" in it:
            k, v = it.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _editor(path) -> None:
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "nano"
    subprocess.call([*shlex.split(editor), str(path)])


def skills_main(args: list[str]) -> int:
    from incanta.skills.loader import TEMPLATE, get_library, user_dir

    cmd = args[0] if args else "list"
    lib = get_library()
    if cmd == "list":
        if not lib.skills:
            _print("No skills found. Create one: incanta skills new my-skill")
        for s in lib.skills.values():
            src = "bundled" if s.bundled else str(s.path)
            trig = f"  [{', '.join(s.triggers[:3])}]" if s.triggers else ""
            _print(f"{s.name:24} {s.description}{trig}\n{'':24} ({src})")
        for path, err in lib.errors.items():
            _print(f"! {path}: {err}")
        return 0
    if cmd == "path":
        _print(str(user_dir()))
        return 0
    if len(args) < 2:
        _print(f"usage: incanta skills {cmd} NAME")
        return 2
    name = args[1]
    if cmd == "show":
        s = lib.get(name)
        if not s:
            _print(f"No skill '{name}'.")
            return 1
        _print(s.path.read_text(encoding="utf-8") if s.path else s.body)
        return 0
    if cmd in ("new", "edit"):
        s = lib.get(name) if cmd == "edit" else None
        if s and s.path and not s.bundled:
            path = s.path
        else:
            d = user_dir()
            d.mkdir(parents=True, exist_ok=True)
            slug = name.lower().replace(" ", "-")
            path = d / f"{slug}.md"
            if not path.exists():
                if s and s.path:  # editing a bundled skill: copy it to the user dir (overrides by name)
                    path.write_text(s.path.read_text(encoding="utf-8"), encoding="utf-8")
                else:
                    path.write_text(TEMPLATE.format(name=slug, phrase=name.replace("-", " ")), encoding="utf-8")
        if sys.stdin.isatty():
            _editor(path)
        _print(f"Skill file: {path}")
        return 0
    if cmd == "run":
        s = lib.get(name)
        if not s:
            _print(f"No skill '{name}'.")
            return 1
        kv = _parse_kv(args[2:])
        extra = (" with " + ", ".join(f"{k}={v}" for k, v in kv.items())) if kv else ""
        return asyncio.run(_run_agent(f"Run the skill '{s.name}'{extra}."))
    _print(__doc__ or "")
    return 2


def macros_main(args: list[str]) -> int:
    from incanta.skills import macros

    cmd = args[0] if args else "list"
    if cmd == "list":
        ms = macros.list_macros()
        if not ms:
            _print("No macros yet. Say 'start recording <name>' to Incanta, do the steps, then 'stop recording'.")
        for m in ms:
            _print(f"{m.name:24} {len(m.steps)} steps  {m.description}")
        return 0
    if len(args) < 2:
        _print(f"usage: incanta macros {cmd} NAME")
        return 2
    name = args[1]
    if cmd == "show":
        m = macros.load_macro(name)
        for i, s in enumerate(m.steps, 1):
            _print(f"{i:3}. {macros.describe_step(s)}" + (f"   (+{s.delay}s)" if s.delay else ""))
        return 0
    if cmd == "delete":
        ok = macros.delete_macro(name)
        _print("Deleted." if ok else f"No macro '{name}'.")
        return 0 if ok else 1
    if cmd == "play":
        from incanta.tools import load_all

        load_all()

        async def go() -> int:
            ok, lines = await macros.play(macros.load_macro(name), _ctx())
            _print("\n".join(lines))
            return 0 if ok else 1

        return asyncio.run(go())
    _print(__doc__ or "")
    return 2


def routines_main(args: list[str]) -> int:
    from incanta.skills import routines
    from incanta.skills.schedule import parse_schedule

    cmd = args[0] if args else "list"
    if cmd == "list":
        items = routines.load()
        if not items:
            _print('No routines. Example: incanta routines add briefing "every weekday at 9:00" "run the morning-briefing skill"')
        for r in items:
            _print(routines.describe(r))
        return 0
    if cmd == "add":
        if len(args) < 4:
            _print('usage: incanta routines add NAME "SCHEDULE" "PROMPT"')
            return 2
        r = asyncio.run(routines.add(args[1], args[2], " ".join(args[3:])))
        _print("Added " + routines.describe(r))
        return 0
    if cmd == "remove" and len(args) > 1:
        hit = routines.remove(args[1])
        _print(("Removed " + ", ".join(r.name for r in hit)) if hit else "No match.")
        return 0 if hit else 1
    if cmd == "test" and len(args) > 1:
        s = parse_schedule(" ".join(args[1:]))
        _print(f"{s.describe()}")
        t = datetime.now()
        for _ in range(5):
            n = s.next_run(t)
            if not n:
                break
            _print(f"  {n:%a %d %b %H:%M}")
            t = n
        return 0
    if cmd == "run" and len(args) > 1:
        match = [r for r in routines.load() if args[1] in (r.id, r.name)]
        if not match:
            _print("No match.")
            return 1
        return asyncio.run(_run_agent(match[0].prompt))
    _print(__doc__ or "")
    return 2


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    group = "skills"
    if args and args[0] in GROUPS:
        group = args.pop(0)
    if args and args[0] in ("-h", "--help", "help"):
        _print(__doc__ or "")
        return 0
    try:
        return {"skills": skills_main, "macros": macros_main, "routines": routines_main}[group](args)
    except (LookupError, ValueError) as e:
        _print(f"error: {e}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
