---
name: standup-setup
description: Get ready for a video standup - mutes distractions, opens the meeting, sets audio, and recaps what you did yesterday.
triggers: ["standup", "set up for standup", "meeting setup", "get me ready for the meeting"]
tools: [do_not_disturb, media_control, set_volume, open_app, focus_window, list_windows, recall, run_command, open_url]
args:
  link: {description: "Meeting URL (uses the remembered standup link if empty)", default: ""}
---
1. media_control("pause") so music stops, and do_not_disturb(on=true).
2. Find the meeting link: use `{{link}}` if given, else recall("standup meeting link"). If you find one, open it with open_url. If not, ask the user for it once and offer to remember it.
3. Set the output volume to a comfortable 60% with set_volume(60).
4. Recap for the user what they worked on, to prepare their update:
   - recall("yesterday work") for remembered notes and session summaries.
   - If a terminal or editor is open in a git repo the user works in, run_command("git -C <repo> log --since=yesterday --author=\"$(git -C <repo> config user.name)\" --oneline") (read-only).
   Give a three-bullet "Yesterday / Today / Blockers" draft in short spoken form.
5. Bring the meeting window to the front with focus_window once it opens.
After the meeting (when the user says "standup's over"): do_not_disturb(false) and media_control("play").
