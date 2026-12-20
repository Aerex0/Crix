---
name: end-of-day
description: Wrap up the workday - summarise what was done, save notes for tomorrow, set tomorrow's reminder, and wind the desktop down.
triggers: ["end of day", "wrap up my day", "i'm done for today", "shut it down for today"]
tools: [recall, remember, set_reminder, list_reminders, list_windows, media_control, do_not_disturb, run_command]
---
1. Ask the user in one question: "What did you get done, and what's first tomorrow?" (skip if they already said it).
2. remember the plan for tomorrow with category "project" (e.g. "Tomorrow: finish the MCP client tests"), and log what was done with remember(..., category="log").
3. set_reminder("<first task tomorrow>", "tomorrow at 9:30") unless the user gives another time.
4. list_reminders and mention anything still due tonight.
5. list_windows: if editors have unsaved changes (a "*" or "●" in the title), warn the user before anything else.
6. Offer to wind down: do_not_disturb(on=true) for the evening, media_control("pause"). Do NOT shut down or log out unless the user explicitly asks.
7. Close with one friendly sentence about what they achieved today.
