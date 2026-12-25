# Contributing to Incanta

Thanks for helping. Incanta controls people's real computers, so every change has to be **simple, tested and
safe**. This guide covers setup, how the code is laid out, how to test, and where help is needed most.

## Ways to help

- **Report a bug:** open an [issue](https://github.com/Aerex0/Incanta/issues) with what you said or typed,
  what happened instead, your distro and desktop, the output of `incanta doctor`, and the relevant lines from
  `incanta service logs`. Remove anything private first.
- **Pick up a known limitation** from the list below. Say in the issue that you're on it, so work isn't
  duplicated.
- **Add a skill:** a Markdown playbook for a common task. It's the easiest first contribution.
- **Add a tool:** something new Incanta can do, such as a setting or an app integration.
- **Add benchmark tasks:** more tasks make `incanta bench` a better measure of the agent.

Report security problems privately through
[GitHub security advisories](https://github.com/Aerex0/Incanta/security/advisories/new), never in a public issue.

## Known limitations

These are the current gaps. Each one is a good place to start.

| Area | Limitation |
|---|---|
| **Desktops** | Used every day only on Hyprland (Arch). The Sway, GNOME, KDE and X11 adapters have unit tests but little real use, so expect rough edges there. |
| **GNOME** | GNOME has no layer-shell, so the orb is an ordinary window there. Listing and focusing windows needs the [Window Calls](https://extensions.gnome.org/extension/4724/window-calls/) extension. |
| **Hotkeys** | `incanta setup hotkeys` writes the binds for Hyprland, Sway and GNOME, and prints them for KDE and X11 (no config file we can safely extend there yet), so those users still bind them by hand. On GNOME the talk key is a tap-to-talk toggle, because GNOME custom shortcuts fire only on key press. |
| **Wayland input** | Typing and clicking go through `ydotool`, which needs the `input` group. Linux grants group memberships only at login, so after install you must log out and back in once: programs already running keep their old group list until then, which is why typing fails until you re-login. |
| **Internet** | The models run on Sarvam, so Incanta needs a connection and a `SARVAM_API_KEY`. There's no offline mode. |
| **Language** | Speech recognition uses English Whisper models and the Kokoro voice is English. Other languages work only by changing `[voice.stt] model` by hand. |
| **Speech without a GPU** | On CPU, Incanta uses the smaller `base.en` Whisper model, which is slower and mishears more names. |
| **App control** | Clicking by name relies on accessibility (AT-SPI). Electron apps and games often expose little, so Incanta falls back to screenshots, which is slower. |
| **Lint** | The codebase has a backlog of `ruff` warnings, and the project has no shared ruff config yet. |
| **CI** | There's no continuous integration yet; tests run only on contributors' machines. |

## Updates needed

In rough order of impact:

1. **CI:** a GitHub Actions workflow that runs `uv run pytest` and `bash -n install.sh` on every pull request.
2. **Ruff config:** pick the rule set in `pyproject.toml`, then clear the backlog one module per pull request.
3. **Desktop testing:** run Incanta day to day on GNOME, KDE or Sway and fix what breaks. Bug reports from
   these desktops are very welcome.
4. **More languages:** pick a multilingual Whisper model and a matching voice from the user's locale.
5. **Packages:** an AUR release, a `.deb` and an `.rpm`, so users don't need the curl installer.

## Set up

```bash
git clone https://github.com/Aerex0/Incanta.git && cd Incanta
uv sync --extra all              # add --extra gpu on NVIDIA
cp .env.example ~/.config/incanta/.env   # then add your SARVAM_API_KEY
uv run incanta doctor            # shows anything missing on your machine
```

Use `uv` for everything: `uv add` and `uv remove` for dependencies, and commit `uv.lock`. Ask in an issue
before adding a dependency.

Try your changes without letting Incanta touch anything: `uv run incanta --dry-run do "close all my windows"`
describes each action instead of doing it.

## Where things are

| Folder | What's in it |
|---|---|
| `src/incanta/brain` | the agent loop, the system prompt, the Sarvam model client, the fast router |
| `src/incanta/tools` | everything Incanta can do, one file per area |
| `src/incanta/desktop` | one adapter per desktop (Hyprland, Sway, GNOME, KDE, X11) |
| `src/incanta/voice` | push-to-talk, wake word, speech recognition (Whisper) and voice (Kokoro) |
| `src/incanta/ui` | the floating orb, cards and the local server they talk to |
| `src/incanta/core` | tool registry, risk levels, kill switch, events |
| `src/incanta/safety` | confirmations, undo, privacy for screenshots |
| `src/incanta/skills` | skills, macros and routines |
| `src/incanta/bench` | `incanta bench`: agent task suites and the speed benchmark |
| `tests` | grouped by area: `brain`, `desktop`, `voice`, `ui`, `system`, `safety`, … |

## Testing

### Run the tests

```bash
uv run pytest                          # everything, about 25 seconds
uv run pytest tests/brain              # one area
uv run pytest -k screen_mode           # tests whose name matches
uv run pytest -x --lf                  # stop at the first failure, rerun what failed last
```

All tests must pass before a pull request. A few are skipped when a tool such as `espeak-ng` isn't installed;
that's expected.

### Write tests

- **Put each test next to its neighbours:** find the existing tests for the code you changed (`git grep` the
  function name in `tests/`), add yours there, and copy their style.
- **Never touch the real machine.** Tests must not move the mouse, type, play sound, change settings or call
  Sarvam. The `conftest.py` files already isolate config, keys and the desktop. Use the fakes they provide:
  the `registry` and `ctx` fixtures and the fake model in `tests/brain/brain_fakes.py`.
- **Test behaviour, not wiring:** feed an input, check the result the user would see or the tool calls that
  ran.
- **Async code** works as plain `async def test_...`, because pytest runs it with `asyncio_mode = "auto"`.

### Check by hand

Unit tests can't see the orb or hear the voice. For changes there, also check on a real desktop:

```bash
uv run incanta doctor                  # every dependency and setting
uv run incanta run                     # the full assistant with the orb, in the foreground
uv run incanta overlay --demo          # the orb's looks and animations, with no agent behind it
uv run incanta bench --validate        # benchmark task files are well formed
uv run incanta bench -k volume         # run matching agent tasks against the real model
```

In your pull request, say what you checked by hand and on which distro and desktop.

## Add a tool

A tool is a typed Python function with `@tool`. The model reads the docstring, so keep it clear and short.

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
| `HIGH` | destructive or privileged: delete, sudo, kill, shutdown | yes, showing the exact command |

Return one short sentence that describes the result, since Incanta may speak it. When something fails, raise
an error with a useful message instead of returning a fake success.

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

Subclass `DesktopAdapter` in `src/incanta/desktop/base.py`. Implement what your desktop can do and raise
`NotSupported` for the rest. Then register the adapter in `_ADAPTERS` and `DETECT_ORDER` in
`src/incanta/desktop/__init__.py`, and add parser tests with real output captured from that desktop.

## Rules for every change

- **Keep it simple.** Fewer concepts, fewer dependencies, a clear path through the code.
- **One job per function and module.** Clear names, type hints on public functions, early returns.
- **Almost no comments.** Good names do the explaining. Comment only on a reason the code can't show.
- **Never weaken safety.** Don't bypass confirmations, the kill switch or the input guard, and don't send
  user data anywhere the user didn't ask for.

## Commits and pull requests

- Use [Conventional Commits](https://www.conventionalcommits.org): `feat(tools): add a screen rotation tool`,
  `fix(overlay): keep the orb on screen after unplugging a monitor`. Lowercase, imperative, no period.
- Keep commits small, one logical change each.
- Keep each pull request to one topic. Small pull requests get reviewed faster.
- Checklist before you open one:
  - [ ] `uv run pytest` passes
  - [ ] the files you changed add no new `uvx ruff check` warnings
  - [ ] new behaviour has tests
  - [ ] you said what you checked by hand, and on which desktop

## License

Incanta is released under the [Apache License 2.0](LICENSE). By contributing, you agree that your work is
released under the same license. Keep the [NOTICE](NOTICE) file in anything you redistribute.
