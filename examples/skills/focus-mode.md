---
name: focus-mode
description: Deep-work session - turns on Do Not Disturb, closes distracting apps, starts lofi, and sets a timer that ends the session.
triggers: ["focus mode", "i need to focus", "deep work", "start a focus session", "pomodoro"]
tools: [do_not_disturb, list_windows, close_window, media_control, open_app, set_volume, set_timer, set_reminder, remember, recall]
args:
  minutes: {description: "Session length in minutes", default: 50}
  music: {description: "What to play", default: "lofi hip hop radio"}
---
1. Call do_not_disturb(on=true) so notifications stay quiet.
2. Call list_windows. Close windows that are clearly distracting with close_window: chat apps (Discord, Slack, Telegram, WhatsApp, Signal), social media and video sites (YouTube, Reddit, X/Twitter, Instagram, Netflix) and games. NEVER close editors, terminals, documents, or anything with unsaved changes; if unsure, leave it open. Tell the user what you closed in one sentence.
3. Music: call recall("focus music") first and prefer what the user likes. Otherwise play "{{music}}": if a music player is running use media_control("play"), else open_app("spotify") and media_control("play"). Set the volume to around 30% with set_volume(30).
4. Call set_timer("{{minutes}} minutes", label="focus").
5. Call set_reminder("Focus session over - stand up, stretch, drink water", "in {{minutes}} minutes") only if set_timer failed.
6. Reply with one short sentence: "Focus mode on for {{minutes}} minutes. I closed X and Y."
When the user later says "end focus mode": do_not_disturb(false), media_control("pause"), cancel the focus timer.
