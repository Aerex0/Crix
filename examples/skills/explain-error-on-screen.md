---
name: explain-error-on-screen
description: Read the error currently on screen (terminal, IDE, dialog), explain it simply and propose or apply a fix.
triggers: ["explain this error", "what's this error", "why is this failing", "help me with this error", "what went wrong"]
tools: [look_at_screen, list_windows, focus_window, web_search, fetch_page, run_command]
---
1. Call look_at_screen with a question like "What error message or stack trace is visible? Quote it exactly, including the file and line." If several windows are visible, focus on the terminal or editor that shows red text or a traceback.
2. Identify: the program/language, the exact error type, the root cause line (the deepest frame in the user's own code, not library frames).
3. If the cause isn't obvious, web_search the exact error message (strip paths and numbers) and fetch_page the best match (prefer official docs, GitHub issues, Stack Overflow answers with high votes).
4. Explain in at most three short spoken sentences: what happened, why, and the fix.
5. Offer to apply the fix. Only if the user agrees and the fix is a command (installing a missing package, fixing permissions, starting a service), run it with run_command. For code fixes, describe the exact edit (file, line, change) instead of typing it, unless the user asks you to type it.
