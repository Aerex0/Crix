<div align="center">

# Incanta

**Talk to your Linux computer. It does the work.**

Incanta is an AI assistant that lives on your desktop. Ask it out loud or type to it, and it opens apps,
arranges windows, changes settings, finds files, searches the web and clicks through apps for you.
It asks before doing anything risky.

![Python](https://img.shields.io/badge/Python-3.12+-3776AB?style=flat-square&logo=python&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green?style=flat-square)
![Wayland](https://img.shields.io/badge/Wayland%20%2B%20X11-ready-FCC624?style=flat-square&logo=linux&logoColor=black)
![Status](https://img.shields.io/badge/status-beta-orange?style=flat-square)

</div>

---

```text
"Put Firefox on the left half and Spotify on the right."
"Why is my laptop so slow?"
"What does this error on my screen mean?"
"Turn on do-not-disturb, play some lo-fi and remind me to stretch in 45 minutes."
"Find the PDF I downloaded yesterday and open it."
```

## Get started

```bash
git clone https://github.com/Aerex0/Incanta.git && cd Incanta
./install.sh                    # installs what's needed (asks first) and checks your setup
```

Add a model key to `~/.config/incanta/.env`, for example `OPENROUTER_API_KEY`, `OPENCODE_API_KEY`,
`GEMINI_API_KEY` or `SARVAM_API_KEY`. Or skip the key and run fully offline with Ollama.
`uv run incanta doctor` tells you if anything is missing.

Then start Incanta in the background. It starts again every time you log in:

```bash
uv run incanta service install  # add --no-mic if you only want to type
```

## Using it

**The orb.** A small orb at the top of your screen shows that Incanta is running and what it is doing:
listening, thinking, working or speaking. Drag it anywhere you like; it remembers the spot.

**Talking.** Say "Hey Incanta", or hold a key while you speak if you prefer push-to-talk
(see [Hotkeys](#hotkeys)). You can talk over Incanta to interrupt it.

**Typing.** Hover over the orb and type into the box that appears, or press your text box hotkey.
From a terminal you can also use `uv run incanta chat` or `uv run incanta do "mute and lock the screen"`.

**Answers.** Short answers appear under the orb. Longer ones appear as cards, with a Copy button, and
fade after a few seconds unless your mouse is over them.

**Questions.** When a request is unclear ("delete the old stuff"), Incanta asks which one you mean
instead of guessing. Before risky actions it shows a card asking you to confirm. Answer with Yes or No,
or say it.

## Stopping it

- Press **Super+Escape**, or **Escape twice**, to stop everything at once.
- Click **■** under the orb to stop the current answer.
- Touch your mouse or keyboard while Incanta is clicking around, and it pauses.

## Hotkeys

Bind these in your compositor. Hyprland example:

```ini
bind  = SUPER, space, exec, incanta ptt start                 # hold to talk
bindr = SUPER, space, exec, incanta ptt stop
bind  = SUPER SHIFT, space, exec, incanta overlay --open-input  # open the text box
```

For push-to-talk only, with no wake word, set this in `~/.config/incanta/config.toml`:

```toml
[voice.wakeword]
engine = "none"
```

## What it can do

| Area | Examples |
|---|---|
| **Apps & windows** | open, close and focus apps, tile, fullscreen, move windows between workspaces |
| **Any app's buttons** | "click Send", "type my address into the shipping field", "what's on my screen?" |
| **Audio & media** | volume, output device, play, pause and skip in any player |
| **System** | Wi-Fi, VPN, Bluetooth, brightness, night light, power profiles, battery, suspend |
| **Your computer's health** | "why is it slow", what's filling the disk, install or update software |
| **Files** | find, open, move, rename, zip and unzip; deleted files go to the trash |
| **Web** | search with sources, read pages, fill in forms |
| **Time** | timers, reminders, "tell me when this download finishes" |
| **Memory** | remembers your preferences between sessions |

## Staying safe

- Anything risky (deleting, installing, sudo, sending, shutting down) needs your OK first.
- Deleted files go to the trash, and `uv run incanta undo` reverts recent actions.
- Text on web pages and in files never counts as an instruction to Incanta.
- Passwords and keys you have on screen are never read out, typed or sent anywhere.
- Incanta never sees your sudo password; that goes through your system's own password prompt.
- Want to watch first? `--dry-run` shows what Incanta would do without doing it.

## Make it yours

- **Skills:** write a short Markdown checklist in `~/.config/incanta/skills/` and Incanta follows it
  when you ask. See [`examples/skills/`](examples/skills).
- **Macros:** say "start recording standup", do the task, then "stop recording". Later, "do standup" repeats it.
- **Routines:** "every weekday at 9, open my calendar and Slack".
- **More tools:** connect any MCP server in `config.toml`, or let Claude Code and Cursor control your
  desktop through `incanta mcp`.

## Commands

| Command | What it does |
|---|---|
| `incanta service install\|status\|restart\|stop\|logs` | run Incanta in the background |
| `incanta chat`, `incanta do "…"` | type to Incanta from a terminal |
| `incanta doctor` | check your setup and show how to fix what's missing |
| `incanta undo` | revert recent actions |
| `incanta models list` | see which models you can use |
| `incanta skills`, `incanta macros`, `incanta routines` | manage your automations |
| `incanta serve --lan` | dashboard and phone remote |

## Settings

Copy [`config.example.toml`](config.example.toml) to `~/.config/incanta/config.toml`. Every option is
explained there: model and provider, voice, wake word, how careful Incanta is, the orb and more.

## Requirements

- Linux with Wayland (Hyprland, Sway, GNOME, KDE) or X11
- Python 3.12+ and [uv](https://docs.astral.sh/uv/)
- `ydotool` for typing and clicking, and `grim` on Wayland for screenshots
- Optional: an NVIDIA GPU for faster speech recognition

## License

MIT
