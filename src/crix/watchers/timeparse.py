"""Deterministic natural-language time parsing (no LLM, no dependencies).

    parse_duration("5 minutes") -> 300.0
    parse_duration("1h30m") -> 5400.0
    parse_when("in 10 minutes") -> datetime
    parse_when("tomorrow at 9am") / ("at 17:30") / ("friday 3pm") / ("tonight") -> datetime

Raises ``ValueError`` when the text cannot be understood.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

NUMBER_WORDS = {
    "zero": 0, "a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17,
    "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40,
    "forty-five": 45, "fifty": 50, "sixty": 60, "ninety": 90, "couple": 2, "few": 3,
}

UNIT_SECONDS = {
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
    "d": 86400, "day": 86400, "days": 86400,
    "w": 604800, "week": 604800, "weeks": 604800,
}

WEEKDAYS = {
    "monday": 0, "mon": 0, "tuesday": 1, "tue": 1, "tues": 1, "wednesday": 2, "wed": 2,
    "thursday": 3, "thu": 3, "thur": 3, "thurs": 3, "friday": 4, "fri": 4,
    "saturday": 5, "sat": 5, "sunday": 6, "sun": 6,
}

PARTS_OF_DAY = {"morning": (9, 0), "noon": (12, 0), "midday": (12, 0), "afternoon": (15, 0),
                "evening": (18, 0), "tonight": (20, 0), "night": (21, 0), "midnight": (0, 0)}

_NUM = r"(\d+(?:\.\d+)?|" + "|".join(sorted((re.escape(k) for k in NUMBER_WORDS), key=len, reverse=True)) + r")"
_UNIT = r"(" + "|".join(sorted(UNIT_SECONDS, key=len, reverse=True)) + r")(?![a-z])"
_DUR_PART = re.compile(_NUM + r"\s*" + _UNIT, re.I)
_CLOCK = re.compile(r"\b(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?(?=\s|$|[,.!?])", re.I)


def _num(tok: str) -> float:
    tok = tok.lower()
    if tok in NUMBER_WORDS:
        return float(NUMBER_WORDS[tok])
    return float(tok)


def _normalise(text: str) -> str:
    t = " " + text.lower().strip() + " "
    t = t.replace("half an hour", "30 minutes").replace("half hour", "30 minutes")
    t = t.replace("quarter of an hour", "15 minutes").replace("quarter hour", "15 minutes")
    t = re.sub(r"\b(an?|one) hour and a half\b", "90 minutes", t)
    t = re.sub(r"(\d+)\s*and a half (hours?)", lambda m: f"{int(m.group(1)) * 60 + 30} minutes", t)
    t = re.sub(r"\btwenty[- ](one|two|three|four|five|six|seven|eight|nine)\b",
               lambda m: str(20 + NUMBER_WORDS[m.group(1)]), t)
    t = re.sub(r"\bthirty[- ](one|two|three|four|five|six|seven|eight|nine)\b",
               lambda m: str(30 + NUMBER_WORDS[m.group(1)]), t)
    t = re.sub(r"\bforty[- ]five\b", "45", t)
    return re.sub(r"\s+", " ", t).strip()


def parse_duration(text: str) -> float:
    """Parse "5 minutes", "1h30m", "an hour and a half", "90s", "2:30" (m:s) → seconds."""
    t = _normalise(text)
    t = re.sub(r"^(for|in|after)\s+", "", t)
    m = re.fullmatch(r"(\d+):(\d{2})(?::(\d{2}))?", t)
    if m:  # h:mm:ss or m:ss
        a, b, c = int(m.group(1)), int(m.group(2)), m.group(3)
        return float(a * 3600 + b * 60 + int(c)) if c else float(a * 60 + b)
    total = 0.0
    found = False
    for m in _DUR_PART.finditer(t):
        total += _num(m.group(1)) * UNIT_SECONDS[m.group(2).lower()]
        found = True
    if not found:
        if re.fullmatch(r"\d+(\.\d+)?", t):
            return float(t) * 60  # bare number = minutes ("set a timer for 5")
        raise ValueError(f"Could not understand the duration '{text}'.")
    if total <= 0:
        raise ValueError("Duration must be positive.")
    return total


def _clock(t: str) -> tuple[int, int] | None:
    """Find a clock time in text: 9, 9am, 9:30, 17:30, 5.15pm, noon, midnight."""
    for word, hm in (("noon", (12, 0)), ("midday", (12, 0)), ("midnight", (0, 0))):
        if re.search(rf"\b{word}\b", t):
            return hm
    for m in _CLOCK.finditer(t):
        hour = int(m.group(1))
        minute = int(m.group(2) or 0)
        ampm = (m.group(3) or "").replace(".", "").lower()
        # bare numbers count as a clock only after "at" or with am/pm or minutes
        if not ampm and m.group(2) is None:
            before = t[: m.start()].rstrip()
            if not before.endswith(("at", "by", "@", "around")):
                continue
        if ampm == "pm" and hour < 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        if hour > 23 or minute > 59:
            continue
        return hour, minute
    return None


def parse_when(text: str, now: datetime | None = None) -> datetime:
    """Turn a natural phrase into an absolute local datetime in the future."""
    now = (now or datetime.now()).replace(microsecond=0)
    raw = text.strip()
    t = _normalise(raw)
    if not t:
        raise ValueError("No time given.")

    # ISO-ish absolute
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(raw, fmt)
            return dt if fmt != "%Y-%m-%d" else dt.replace(hour=9)
        except ValueError:
            pass

    # relative: "in 10 minutes", "10 minutes from now", "after an hour"
    m = re.match(r"^(in|after)\s+(.+)$", t) or re.match(r"^(.+?)\s+(from now|later)$", t)
    if m:
        part = m.group(2) if m.group(1) in ("in", "after") else m.group(1)
        return now + timedelta(seconds=parse_duration(part))
    if re.fullmatch(r"(an?|\d+|one|two|three|four|five|ten|fifteen|twenty|thirty)\s+\w+", t):
        try:
            return now + timedelta(seconds=parse_duration(t))
        except ValueError:
            pass

    day: datetime | None = None
    explicit_day = False
    if re.search(r"\b(day after tomorrow)\b", t):
        day, explicit_day = now + timedelta(days=2), True
    elif re.search(r"\b(tomorrow|tmrw|tmr)\b", t):
        day, explicit_day = now + timedelta(days=1), True
    elif re.search(r"\btoday\b", t):
        day, explicit_day = now, True
    else:
        m = re.search(r"\b(next\s+)?(" + "|".join(sorted(WEEKDAYS, key=len, reverse=True)) + r")\b", t)
        if m:
            target = WEEKDAYS[m.group(2)]
            delta = (target - now.weekday()) % 7
            if delta == 0 or m.group(1):
                delta = delta or 7
            day, explicit_day = now + timedelta(days=delta), True

    hm = _clock(t)
    if hm is None:
        for word, val in PARTS_OF_DAY.items():
            if re.search(rf"\b{word}\b", t):
                hm = val
                break
    if hm is None and not explicit_day:
        raise ValueError(f"Could not understand the time '{text}'.")
    if hm is None:
        hm = (9, 0)

    base = day or now
    dt = base.replace(hour=hm[0], minute=hm[1], second=0)
    if dt <= now:
        ampm_given = bool(re.search(r"\b\d{1,2}(?::\d{2})?\s*(am|pm|a\.m\.|p\.m\.)", t))
        is_clock_24 = bool(re.search(r"\b\d{1,2}:\d{2}\b", t)) and hm[0] >= 13
        if not explicit_day and not ampm_given and not is_clock_24 and hm[0] < 12 and dt + timedelta(hours=12) > now:
            # "at 9" said at 10am means 9pm
            dt = dt + timedelta(hours=12)
        else:
            dt = dt + timedelta(days=1)
    return dt


def humanize_delta(seconds: float) -> str:
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds} second{'s' * (seconds != 1)}"
    minutes, s = divmod(seconds, 60)
    if minutes < 60:
        out = f"{minutes} minute{'s' * (minutes != 1)}"
        return out + (f" {s} seconds" if s and minutes < 5 else "")
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} hour{'s' * (hours != 1)}" + (f" {minutes} minutes" if minutes else "")
    days = hours // 24
    return f"{days} days"


def humanize_time(dt: datetime, now: datetime | None = None) -> str:
    now = now or datetime.now()
    clock = dt.strftime("%-I:%M %p") if dt.minute else dt.strftime("%-I %p")
    if dt.date() == now.date():
        return f"today at {clock}"
    if dt.date() == (now + timedelta(days=1)).date():
        return f"tomorrow at {clock}"
    if (dt - now).days < 7:
        return f"{dt.strftime('%A')} at {clock}"
    return dt.strftime("%b %-d at ") + clock
