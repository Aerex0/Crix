# Contributing to Incanta

Thanks for helping. Incanta controls people's real computers, so the bar is: **simple, tested, and safe**.

## Ways to help

- **Report a bug:** open an [issue](https://github.com/Aerex0/Incanta/issues) with what you said or typed,
  what happened, your desktop (Hyprland, GNOME, …), the output of `incanta doctor`, and the relevant part of
  `incanta service logs`.
- **Add a skill:** a Markdown playbook for a task people do often. It's the easiest first contribution.
- **Add a tool:** a new thing Incanta can do, such as a setting or an app integration.
- **Improve desktop support:** make GNOME, KDE, Sway or X11 work as well as Hyprland.
- **Add benchmark tasks:** `incanta bench` scores models on desktop tasks, and more tasks make it more useful.

Security problems should be reported privately through GitHub's
[security advisories](https://github.com/Aerex0/Incanta/security/advisories/new), not in a public issue.

## Set up

```bash
git clone https://github.com/Aerex0/Incanta.git && cd Incanta
uv sync --extra all            # add --extra gpu on NVIDIA
uv run pytest                  # the whole suite runs in about 30 seconds
uvx ruff check <files you changed>
```

Use `uv` for everything: `uv add` and `uv remove` for dependencies, and commit `uv.lock`.

## Where things are

| Folder | What's in it |
|---|---|
| `src/incanta/brain` | the agent loop, the system prompt, model providers |
| `src/incanta/tools` | everything Incanta can do, one file per area |
| `src/incanta/desktop` | one adapter per desktop (Hyprland, Sway, GNOME, KDE, X11) |
| `src/incanta/voice` | wake word, speech-to-text, text-to-speech, push-to-talk |
| `src/incanta/ui` | the floating orb, cards and the local server |
| `src/incanta/core` | tool registry, safety modes, kill switch, events |
| `src/incanta/skills` | skills, macros and routines |
| `tests` | mirrors `src`; `tests/brain` tests `src/incanta/brain` |

## Add a tool

A tool is a typed Python function with `@tool`. The docstring is what the model reads, so make it clear and short.

```python
from incanta.core.tools import Risk, tool


@tool(risk=Risk.LOW, category="media")
async def media_control(action: str) -> str:
    """Control the active media player.

    Args:
        action: play, pause, toggle, next or previous.
    """
    ...
```

Pick the risk honestly, because it decides whether the user is asked first:

| Risk | Use for | Asks first? |
|---|---|---|
| `SAFE` | reading only: list windows, get the volume | no |
| `LOW` | reversible: click, type, volume, focus a window | no |
| `MEDIUM` | lasting changes: write a file, install, toggle Wi-Fi | yes |
| `HIGH` | destructive or privileged: delete, sudo, kill, shutdown | yes, with the exact command |

Return a short sentence that describes the result; Incanta may speak it. Raise an error with a useful message
when something fails, and don't return a fake success.

## Add a skill

Skills are Markdown files with a small header. Put yours in [`examples/skills`](examples/skills):

```markdown
---
name: focus-mode
description: Turns on Do Not Disturb, closes distracting apps and starts music.
triggers: ["focus mode", "i need to focus"]
tools: [do_not_disturb, list_windows, close_window, media_control, set_timer]
---
1. Call do_not_disturb(on=true).
2. Close chat and social apps with close_window. Never close editors or terminals.
3. Play lo-fi with media_control and set a 50 minute timer.
```

List only the tools the skill needs, and write the steps as instructions to Incanta.

## Support a desktop

Subclass `DesktopAdapter` in `src/incanta/desktop/base.py`, implement the methods your desktop can do, and
raise `NotSupported` for the rest. Then register it in `_ADAPTERS` and `DETECT_ORDER` in
`src/incanta/desktop/__init__.py`.

## Rules for every change

- **Keep it simple.** Fewer concepts, fewer dependencies, a clear path through the code. Ask in an issue
  before adding a dependency.
- **One job per function and module.** Clear names, type hints on public functions, early returns.
- **Almost no comments.** Good names do the explaining. Comment only on a reason the code can't show.
- **Test what you change.** Tests must never move the real mouse, type, or change system settings; use fakes.
- **Never weaken safety.** Don't bypass confirmations, the kill switch or the input guard, and don't send
  user data anywhere the user didn't ask for.

## Commits and pull requests

- Use [Conventional Commits](https://www.conventionalcommits.org): `feat(tools): add a screen rotation tool`,
  `fix(overlay): keep the orb on screen after unplugging a monitor`. Lowercase, imperative, no period.
- Keep commits small, one logical change each.
- Before opening a pull request, make sure `uv run pytest` passes and the files you changed add no new
  `ruff` warnings. Say what you tested by hand, and on which desktop.
- One topic per pull request. Small pull requests get reviewed faster.

By contributing, you agree that your work is released under the [MIT License](LICENSE).
