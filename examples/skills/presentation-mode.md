---
name: presentation-mode
description: Prepare the desktop for presenting or screen sharing - silence notifications, hide private apps, set brightness and volume, open the slides.
triggers: ["presentation mode", "i'm presenting", "screen share mode", "get ready to present"]
tools: [do_not_disturb, list_windows, close_window, focus_window, open_app, set_volume, set_brightness, media_control, find_files, run_command]
args:
  file: {description: "Slides file or URL to open", default: ""}
---
1. do_not_disturb(on=true) and media_control("pause").
2. list_windows. Ask before closing anything; suggest closing private or noisy apps (chat, email, password managers, personal browser windows, music players). Close only what the user approves with close_window.
3. Keep the screen awake: run_command("systemd-inhibit --what=idle:sleep --who=Incanta --why='Presenting' sleep 3h &") (tell the user it lasts three hours or until "presentation over").
4. If set_brightness is available, set brightness to 100. Set volume to 70% with set_volume(70) in case of videos.
5. Slides: open `{{file}}` if given (open_app for a file path, open_url for a link). Otherwise find_files for the newest .pdf/.odp/.pptx/.key in ~/Documents and ~/Downloads from the last 7 days and ask "Open <name>?".
6. focus_window on the slides and say "You're ready. Say 'presentation over' when you're done."
When the user says "presentation over": do_not_disturb(false), run_command("pkill -f \"systemd-inhibit --what=idle:sleep --who=Incanta\""), and restore the volume.
