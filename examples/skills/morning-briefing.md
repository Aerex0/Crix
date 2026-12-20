---
name: morning-briefing
description: Start-of-day briefing - time, weather, calendar-ish reminders, system health and the top news, spoken in under a minute.
triggers: ["morning briefing", "good morning", "brief me", "what's my day look like"]
tools: [get_time, get_date, web_search, list_reminders, recall, system_health, set_volume, media_control]
args:
  city: {description: "City for the weather", default: ""}
  topics: {description: "News topics", default: "technology, world"}
---
Give the user a warm, fast briefing. Speak it as one flowing summary, not a list. Keep it under 60 seconds of speech.

1. Call get_date and get_time. Open with a greeting that fits the time of day.
2. Weather: if `{{city}}` is empty, call recall("city where the user lives"). Then web_search("weather today in <city>") and summarise in one sentence (now + high/low + rain chance).
3. Call list_reminders and mention anything due today.
4. Call recall("today plans deadlines") and mention any open commitments you find.
5. Call system_health. Only mention it if something needs attention (battery under 30%, disk over 90% full, updates pending, high temperature).
6. News: web_search("top {{topics}} news today") and give the two or three biggest headlines, one short sentence each.
7. End with one actionable suggestion for the day (e.g. "You have the standup at 10, want me to set it up at 9:55?").
8. If the user asked for music in the morning before (recall "morning music"), offer to start it with media_control.
