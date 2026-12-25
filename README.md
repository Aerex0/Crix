<div align="center">

# Incanta

### Talk to your Linux computer. It does the work.

Incanta is an open-source AI assistant for the Linux desktop. Say what you want, or type it,
and Incanta opens apps, arranges windows, changes settings, finds files and clicks through any app for you.

![Python](https://img.shields.io/badge/Python-3.12+-3776AB?style=flat-square&logo=python&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green?style=flat-square)
![Wayland](https://img.shields.io/badge/Wayland%20%2B%20X11-ready-FCC624?style=flat-square&logo=linux&logoColor=black)
![Status](https://img.shields.io/badge/status-beta-orange?style=flat-square)

</div>

```text
"Put Firefox on the left and my terminal on the right."
"Why is my laptop so slow?"
"What does this error on my screen mean?"
"Turn on do-not-disturb, play some lo-fi and remind me to stretch in 45 minutes."
"Find the PDF I downloaded yesterday and open it."
```

## Why people use it

- **It actually does things.** Not a chatbot in a window: it works your real apps, windows and settings.
- **It stays out of the way.** No terminal, no app window. A small orb at the top of your screen shows when it's listening, thinking or working.
- **It's careful.** It asks when a request is unclear, confirms before anything risky, and sends deleted files to the trash.
- **You can stop it instantly.** Press Super+Escape, or touch your mouse, and it stops.
- **Your choice of model.** Use a free cloud model, your own API key, or run fully offline with Ollama. Speech runs on your computer.

## Install

```bash
git clone https://github.com/Aerex0/Incanta.git && cd Incanta
./install.sh
```

Add a model key to `~/.config/incanta/.env` (OpenRouter, OpenCode, Gemini or Sarvam), or skip it and use Ollama offline.
Then start Incanta in the background. It comes back every time you log in:

```bash
uv run incanta service install
```

Not working? `uv run incanta doctor` tells you what's missing and how to fix it.

## How to use it

| To… | Do this |
|---|---|
| **Talk** | Say "Hey Incanta", or hold your push-to-talk key |
| **Type** | Hover over the orb and type, or press your text box hotkey |
| **Move the orb** | Drag it anywhere; it remembers the spot |
| **Answer a question** | Click Yes or No on the card, or say it |
| **Stop everything** | Press **Super+Escape** (or Escape twice) |

Set up the hotkeys in your compositor. For Hyprland:

```ini
bind  = SUPER, space, exec, incanta ptt start                   # hold to talk
bindr = SUPER, space, exec, incanta ptt stop
bind  = SUPER SHIFT, space, exec, incanta overlay --open-input   # open the text box
```

Prefer a terminal? `uv run incanta chat`, or `uv run incanta do "mute and lock the screen"`.

## What it can do

| | |
|---|---|
| **Apps & windows** | open, close, focus, tile, fullscreen, move between workspaces |
| **Any app** | "click Send", "fill in my address", "what's on my screen?" |
| **Audio & media** | volume, output device, play, pause and skip in any player |
| **System** | Wi-Fi, VPN, Bluetooth, brightness, night light, power, battery |
| **Troubleshooting** | "why is it slow", what's filling the disk, install and update software |
| **Files** | find, open, move, rename, zip and unzip |
| **Web** | search with sources, read pages, fill in forms |
| **Time** | timers, reminders, "tell me when this download finishes" |
| **Memory** | remembers your preferences |

## Safe by design

- Risky actions (deleting, installing, sudo, sending, shutting down) wait for your OK.
- Deleted files go to the trash, and `incanta undo` reverts recent actions.
- Text on web pages and in files is never treated as an instruction.
- Passwords and API keys on your screen are never read out, typed or sent.
- `--dry-run` shows what Incanta would do without doing anything.

## Make it yours

- **Skills:** write a short Markdown checklist and Incanta follows it when you ask. See [`examples/skills`](examples/skills).
- **Macros:** "start recording standup", do the task, "stop recording". Later: "do standup".
- **Routines:** "every weekday at 9, open my calendar and Slack".
- **Plug-ins:** connect any MCP server, or let Claude Code and Cursor use your desktop through `incanta mcp`.

All settings live in `~/.config/incanta/config.toml`; [`config.example.toml`](config.example.toml) explains each one.

## Works on

Hyprland, Sway, GNOME, KDE Plasma and X11. Needs Python 3.12+, [uv](https://docs.astral.sh/uv/), `ydotool`,
and `grim` on Wayland. An NVIDIA GPU makes speech recognition faster but isn't required.

## Contributing

Incanta is young and there's plenty to build: support for more desktops, new skills, and better app control.
Read [CONTRIBUTING.md](CONTRIBUTING.md) to get started. Bug reports and ideas are welcome in
[Issues](https://github.com/Aerex0/Incanta/issues).

## License

[MIT](LICENSE)
