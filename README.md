<div align="center">

# Incanta

**Talk to your Linux computer. It does the work.**

A voice-controlled AI operator for the Linux desktop. Incanta sees your screen, presses the right buttons,
runs your system, and asks before doing anything risky. It works on free models or fully offline.

![Python](https://img.shields.io/badge/Python-3.12+-3776AB?style=flat-square&logo=python&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green?style=flat-square)
![Wayland](https://img.shields.io/badge/Wayland%20%2B%20X11-ready-FCC624?style=flat-square&logo=linux&logoColor=black)
![MCP](https://img.shields.io/badge/MCP-server%20%2B%20client-8A2BE2?style=flat-square)
![Status](https://img.shields.io/badge/status-beta-orange?style=flat-square)

</div>

---

```text
"Hey Incanta, put Firefox on the left half and Spotify on the right."
"Why is my laptop so slow?"
"What does this error on my screen mean?"
"Click 'Accept all' and close the tab."
"Turn on do-not-disturb, play some lo-fi, and remind me to stretch in 45 minutes."
"Start recording… open my editor, terminal and Slack… save that as standup."   →   "do standup"
```

## Why Incanta

- **It uses apps the way you do.** Incanta reads the accessibility tree (AT-SPI) to find buttons, menus and fields by name. For apps without one it falls back to a vision model over a numbered screenshot. After each step it checks that the action worked.
- **It needs no API keys.** It runs on free OpenRouter / OpenCode models, the Gemini free tier, or fully offline with Ollama. Speech runs locally with faster-whisper and Kokoro, on the GPU when you have one.
- **It's fast.** Common commands ("volume 30", "next song", "workspace 3", "lock screen") skip the LLM and run in milliseconds. Replies are spoken sentence by sentence while the model is still thinking, and you can interrupt at any time.
- **It works on your desktop.** Hyprland, Sway, GNOME, KDE Plasma and X11, plus PipeWire, MPRIS, NetworkManager, BlueZ, brightness, power, and every major package manager.
- **It's safe enough to give real power.** Every action has a risk level. Shell commands are parsed rather than pattern-matched, so `bash -c "rm -rf ~"` gets caught. Deletions go to the trash, `incanta undo` reverts actions, and everything is written to an audit log.
- **You can extend it.** Drop a Markdown skill into a folder, record macros by voice, schedule routines, plug in any MCP server, or let Claude Code / Cursor drive your desktop through `incanta mcp`.

## Quick start

```bash
git clone https://github.com/Aerex0/Incanta.git && cd Incanta
./install.sh            # installs system packages (asks first), uv, Incanta, and runs `incanta doctor`
```

Or by hand:

```bash
uv sync --extra voice                 # add --extra gpu on NVIDIA for ~10x faster speech
cp .env.example ~/.config/incanta/.env   # add a free OPENROUTER_API_KEY / OPENCODE_API_KEY, or skip for Ollama
uv run incanta doctor                    # tells you exactly what's missing and how to fix it
uv run incanta                           # say "Hey Incanta"
```

Run it in the background, started at every login. A small orb at the top of the screen shows that it is running: hover it to type a command, hold a hotkey bound to `incanta ptt start` / `incanta ptt stop` to talk, drag it anywhere (it remembers the spot and the monitor, and moves to another screen if that one is unplugged), and longer answers appear as cards under it.

To stop Incanta at once, press **Super+Escape** (or Escape twice). It cancels the current task, answers any pending question with no and releases held keys.

```bash
uv run incanta service install           # add --no-mic to type into the orb instead of talking
uv run incanta service logs              # also: status | stop | restart | uninstall
```

Typing instead of talking:

```bash
uv run incanta chat                      # text chat in the terminal
uv run incanta do "mute and lock the screen"
```

## What it can do

| Area | Examples |
|---|---|
| **Apps & windows** | open/close/focus apps, move windows between workspaces, tile, fullscreen, float, list monitors |
| **Any UI** | "click Send", "type my address into the shipping field", "what's on my screen?", numbered-mark clicking |
| **Keyboard & mouse** | type text, press shortcuts, click, scroll, drag, dictation with "new line" / "scratch that" |
| **Audio & media** | volume per app, switch output device, play/pause/next on any MPRIS player |
| **System** | Wi-Fi, VPN, Bluetooth, brightness, night light, power profiles, battery, suspend/reboot |
| **Sysadmin** | "why is my computer slow", disk hogs, failed services, install/update/remove packages, kill processes |
| **Files** | "find the PDF I downloaded yesterday", open, move, rename, archive, extract, delete to trash |
| **Shell** | any command, analysed for risk first; long jobs run in the background and tell you when they finish |
| **Web** | search with sources, read pages, open URLs, browser automation for multi-step web tasks |
| **Memory** | remembers your preferences and facts across sessions |
| **Time** | timers, reminders in plain language, "tell me when this download finishes", battery warnings |
| **Skills & macros** | Markdown playbooks, teach-by-doing macros, scheduled routines |

`incanta tools` lists all 128 tools with their risk levels.

## How it works

```text
 mic → wake word → VAD → speech-to-text ─┐
 phone / web dashboard / overlay ────────┼─▶ fast-path router ──▶ tool
 terminal (incanta chat / incanta do) ─────────┤         │ no match
 other agents (incanta mcp) ────────────────┘         ▼
                                           LLM agent loop ⇄ tools ──▶ desktop · input · accessibility tree
                                                 │                    vision · system · shell · web · MCP
                                                 ▼
                                    text-to-speech, streamed sentence by sentence
```

Every capability is a plain Python function with `@tool`. The same tool serves the voice agent, the terminal, the web UI and the MCP server.

```python
from incanta.core.tools import tool, Risk

@tool(risk=Risk.LOW, category="media")
async def media_control(action: str) -> str:
    """Control the active media player.

    Args:
        action: play, pause, toggle, next or previous.
    """
    ...
```

## Safety

| Risk | Examples | Default (`normal` mode) |
|---|---|---|
| safe | list windows, read the screen, battery level | runs |
| low | type, click, volume, play/pause, focus a window | runs |
| medium | write or move files, install a package, toggle Wi-Fi | asks first |
| high | delete, sudo, kill, shutdown, disk operations | asks first, showing the exact command |

Confirm by voice ("yes" / "no"), from the overlay, or from your phone. Switch modes with `--mode careful|normal|trusted`, or rehearse with `--dry-run`. sudo goes through your askpass helper or polkit, so Incanta never sees your password. Everything is logged to `~/.local/state/incanta/audit.jsonl`.

## Make it yours

**Skills** are Markdown playbooks in `~/.config/incanta/skills/`:

```markdown
---
name: focus-mode
description: Silence distractions and start deep work
triggers: ["focus mode", "time to focus"]
---
1. Turn on do-not-disturb with do_not_disturb.
2. Close chat apps (Discord, Slack, Telegram) with close_window.
3. Play a lo-fi playlist with media_control or open_app.
4. Set a 50 minute timer and say "Focus mode on."
```

See [`examples/skills/`](examples/skills) for more.

**Macros:** say "start recording standup", do the task by voice, then "stop recording". Afterwards, "do standup" replays it.

**Routines:** "every weekday at 9, read my calendar and open Slack".

**MCP servers:** add any MCP server to `config.toml` and its tools become voice commands:

```toml
[[mcp.servers]]
name = "github"
command = "npx"
args = ["-y", "@modelcontextprotocol/server-github"]
```

**Incanta as an MCP server:** give Claude Code or Cursor safe control of your desktop:

```bash
claude mcp add incanta -- uv --directory /path/to/Incanta run incanta mcp
```

## Commands

| Command | What it does |
|---|---|
| `incanta` / `incanta run` | voice assistant (`--text` to type, `--no-mic` to take typed commands from the orb only, `--wake none` for push-to-talk) |
| `incanta chat`, `incanta do "…"` | text chat, one-shot command |
| `incanta serve [--lan]` | web dashboard; `--lan` adds a QR code for the phone remote |
| `incanta service install\|status\|stop\|logs` | run in the background as a systemd user service (`--no-mic` for typing only) |
| `incanta overlay` | the floating orb: status, a text box (hover it, or bind `incanta overlay --open-input` to a hotkey), reply cards and confirm buttons. Drag it anywhere |
| `incanta ptt toggle` | push-to-talk, for binding to a hotkey |
| `incanta doctor [--fix]` | checks your setup and prints install commands for what's missing |
| `incanta models list\|pick` | free and local models available to you |
| `incanta skills`, `incanta macros`, `incanta routines` | manage your automations |
| `incanta undo [--list]` | revert recent actions |
| `incanta mcp` | expose Incanta's tools to other agents |
| `incanta bench` | IncantaBench: score a model on 52 desktop tasks, with tools simulated |

## Configuration

Copy [`config.example.toml`](config.example.toml) to `~/.config/incanta/config.toml`. Every option is documented there: provider and model, voice engines, wake word, safety mode, desktop overrides, MCP servers, and UI.

**Free models:** with `OPENCODE_API_KEY` or `OPENROUTER_API_KEY` set, `model = "auto"` picks a free model that supports tool calling, and switches to the next one when a model is rate-limited.

**Offline:** `ollama pull qwen3:8b`, then set `provider = "ollama"`.

## Requirements

- Linux with Wayland (Hyprland, Sway, GNOME, KDE) or X11
- Python 3.12+ and [uv](https://docs.astral.sh/uv/)
- `ydotool` for typing and clicking, plus `grim` (Wayland) for screenshots
- Optional: an NVIDIA GPU for fast local speech, and AT-SPI enabled for app control (`incanta doctor` explains how)

## Roadmap

- Mouse grid for hands-free pointing ("show grid … 7 … 3 … click")
- Semantic file search ("the tax PDF from last week")
- Owner voice verification before privileged actions
- Bundled "hey incanta" wake-word model
- Flatpak, Nix flake and an AUR release

## Contributing

Issues and PRs are welcome, especially new desktop adapters, skills and IncantaBench tasks. Run the tests with `uv run pytest`.

## License

MIT
