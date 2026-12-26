<div align="center">

# Incanta

### Talk to your Linux computer. It does the work.

Incanta is an open-source AI assistant for the Linux desktop. Say what you want, or type it,
and Incanta opens apps, arranges windows, changes settings, finds files and clicks through any app for you.

![Python](https://img.shields.io/badge/Python-3.12+-3776AB?style=flat-square&logo=python&logoColor=white)
![License](https://img.shields.io/badge/License-Apache%202.0-blue?style=flat-square)
![Wayland](https://img.shields.io/badge/Wayland%20%2B%20X11-ready-FCC624?style=flat-square&logo=linux&logoColor=black)
![Status](https://img.shields.io/badge/status-beta-orange?style=flat-square)

</div>

<video controls playsinline width="100%" poster="https://cdn.jsdelivr.net/gh/Aerex0/Incanta@main/assets/demo-thumbnail.jpg" src="https://cdn.jsdelivr.net/gh/Aerex0/Incanta@main/assets/demo.mp4">
  Your browser doesn't support embedded video. <a href="assets/demo.mp4">Download the 74-second demo</a>.
</video>

*74-second demo — launch apps side by side, move a PDF to another workspace, and follow a link from the page, all by voice.*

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
- **Your voice stays on your computer.** Speech recognition and the voice run locally. Only the text of your request goes to the model.

## Install

```bash
curl -fsSL https://raw.githubusercontent.com/Aerex0/Incanta/main/install.sh | bash
```

The installer sets everything up and asks for your [Sarvam](https://dashboard.sarvam.ai) API key, the only key
Incanta needs. When it finishes, the orb is at the top of your screen and Incanta starts every time you log in.

Not working? `incanta doctor` tells you what's missing and how to fix it.

## How to use it

| To… | Do this |
|---|---|
| **Talk** | Say "Hey Incanta", or hold your push-to-talk key |
| **Type** | Hover over the orb and type, or press your text box hotkey |
| **Move the orb** | Drag it anywhere; it remembers the spot |
| **Answer a question** | Click Yes or No on the card, or say it |
| **Stop everything** | Press **Super+Escape** (or Escape twice) |

The installer sets up the hotkeys for you. Hold **Super+Space** to talk and press
**Super+Shift+Space** for the text box. Any time later, `incanta setup hotkeys` writes
them again (Hyprland, Sway and GNOME are done automatically; on KDE and X11 it prints
the commands to bind). On GNOME the talk key is a tap-to-talk toggle, since GNOME
custom shortcuts have no key-release event.

For reference, the Hyprland binds that get written are:

```ini
bind  = SUPER, space, exec, incanta ptt start                   # hold to talk
bindr = SUPER, space, exec, incanta ptt stop
bind  = SUPER SHIFT, space, exec, incanta overlay --open-input   # open the text box
```

Prefer a terminal? `incanta chat`, or `incanta do "mute and lock the screen"`.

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

Hyprland, Sway, GNOME, KDE Plasma and X11, on Arch, Debian/Ubuntu, Fedora and openSUSE. The installer brings
everything else. An NVIDIA GPU makes speech recognition faster but isn't required.

Models: `sarvam-105b` thinks, `sarvam-105b-conversations` handles quick replies and `glm5.3-flash` looks at your
screen, all through Sarvam. Change them in `[llm]` in the settings.

## Contributing

Incanta is young and there's plenty to build: better support for more desktops, new skills, and smarter app
control. [CONTRIBUTING.md](CONTRIBUTING.md) covers setup, testing, known limitations and where help is needed most. Bug reports and ideas are welcome in
[Issues](https://github.com/Aerex0/Incanta/issues).

## License

[Apache 2.0](LICENSE). If you ship Incanta or build on it, keep the [NOTICE](NOTICE) file so the project is credited.
