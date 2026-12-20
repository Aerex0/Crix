---
name: git-commit-helper
description: Look at the current repo's changes and write a clear conventional commit message; commit only when the user says so.
triggers: ["write a commit message", "commit my changes", "help me commit", "what did i change"]
tools: [run_command, list_windows, recall]
args:
  repo: {description: "Repository path (defaults to the focused terminal's directory)", default: ""}
---
1. Find the repo: use `{{repo}}` if given. Otherwise check list_windows for the focused terminal/editor title (it usually contains the path), or recall("current project path"). Confirm the path with run_command("git -C <repo> rev-parse --show-toplevel").
2. run_command("git -C <repo> status --short") and run_command("git -C <repo> diff --stat"). If nothing is staged, look at unstaged changes: run_command("git -C <repo> diff | head -400"); else run_command("git -C <repo> diff --cached | head -400").
3. Check the repo's style: run_command("git -C <repo> log --oneline -10") and match it (conventional commits like "feat: ...", "fix(scope): ..." if the history uses them).
4. Write the message: a subject under 72 characters in the imperative mood, a blank line, then two to four bullets explaining WHAT changed and WHY. Read the subject aloud and show the full message.
5. Warn if you see things that shouldn't be committed: .env files, keys, large binaries, debug prints, merge markers.
6. Only if the user says "commit it": stage what they approve (ask if unstaged changes should be included) and run run_command("git -C <repo> commit -m '<subject>' -m '<body>'"). Never push unless asked explicitly.
