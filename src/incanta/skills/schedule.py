"""Deterministic recurring-schedule parser.

Understands:
  every 30 minutes | every hour | hourly | every 2 hours
  every day at 9 | daily at 9:00 | every morning | every evening at 7
  every weekday at 9:00 | weekdays at 9am | every weekend at 10
  every monday and friday at 18:00 | on tuesdays at 5pm
  at 17:30 (once, next occurrence) | tomorrow at 8 (once)
  cron: "0 9 * * 1-5"
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from incanta.watchers.timeparse import PARTS_OF_DAY, WEEKDAYS, _clock, _normalise, parse_duration, parse_when

DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


@dataclass
class Schedule:
    kind: str  # interval | weekly | once | cron
    interval: float = 0.0  # seconds
    days: list[int] = field(default_factory=lambda: list(range(7)))
    times: list[tuple[int, int]] = field(default_factory=list)
    at: float = 0.0  # unix ts for "once"
    cron: str = ""
    text: str = ""

    def next_run(self, after: datetime) -> datetime | None:
        after = after.replace(microsecond=0)
        if self.kind == "interval":
            return after + timedelta(seconds=self.interval)
        if self.kind == "once":
            dt = datetime.fromtimestamp(self.at)
            return dt if dt > after else None
        if self.kind == "cron":
            return _cron_next(self.cron, after)
        for add in range(0, 8):
            day = after + timedelta(days=add)
            if day.weekday() not in self.days:
                continue
            for h, m in sorted(self.times):
                cand = day.replace(hour=h, minute=m, second=0)
                if cand > after:
                    return cand
        return None

    def describe(self) -> str:
        if self.kind == "interval":
            s = int(self.interval)
            if s % 3600 == 0:
                n = s // 3600
                return "every hour" if n == 1 else f"every {n} hours"
            if s % 60 == 0:
                return f"every {s // 60} minutes"
            return f"every {s} seconds"
        if self.kind == "once":
            return "once at " + datetime.fromtimestamp(self.at).strftime("%a %d %b %H:%M")
        if self.kind == "cron":
            return f"cron {self.cron}"
        times = ", ".join(f"{h:02d}:{m:02d}" for h, m in sorted(self.times))
        d = sorted(self.days)
        if d == list(range(7)):
            days = "every day"
        elif d == [0, 1, 2, 3, 4]:
            days = "weekdays"
        elif d == [5, 6]:
            days = "weekends"
        else:
            days = ", ".join(DAY_NAMES[i] for i in d)
        return f"{days} at {times}"

    def to_dict(self) -> dict:
        return {"text": self.text}


_CRON = re.compile(r"^\s*([\d*/,\-]+)\s+([\d*/,\-]+)\s+([\d*/,\-]+)\s+([\d*/,\-]+)\s+([\d*/,\-]+)\s*$")


def _cron_field(spec: str, lo: int, hi: int) -> set[int]:
    out: set[int] = set()
    for part in spec.split(","):
        step = 1
        if "/" in part:
            part, s = part.split("/")
            step = int(s)
        if part == "*":
            a, b = lo, hi
        elif "-" in part:
            a, b = (int(x) for x in part.split("-"))
        else:
            a = b = int(part)
        out.update(range(a, b + 1, step))
    return out


def _cron_next(expr: str, after: datetime) -> datetime | None:
    m = _CRON.match(expr)
    if not m:
        return None
    mins = _cron_field(m.group(1), 0, 59)
    hours = _cron_field(m.group(2), 0, 23)
    doms = _cron_field(m.group(3), 1, 31)
    months = _cron_field(m.group(4), 1, 12)
    dows = {d % 7 for d in _cron_field(m.group(5), 0, 7)}  # cron: 0/7 = Sunday
    cand = after.replace(second=0) + timedelta(minutes=1)
    for _ in range(60 * 24 * 370):
        cron_dow = (cand.weekday() + 1) % 7
        if (cand.month in months and cand.day in doms and cron_dow in dows
                and cand.hour in hours and cand.minute in mins):
            return cand
        cand += timedelta(minutes=1)
    return None


def parse_schedule(text: str, now: datetime | None = None) -> Schedule:
    """Parse a schedule phrase. Raises ValueError if not understood."""
    raw = text.strip()
    if _CRON.match(raw):
        _cron_field(_CRON.match(raw).group(1), 0, 59)  # validate
        return Schedule("cron", cron=raw, text=raw)
    t = _normalise(raw)

    # intervals
    if t in ("hourly", "every hour"):
        return Schedule("interval", interval=3600, text=raw)
    m = re.match(r"^every\s+(.+?)$", t)
    if m and not re.search(r"\b(at|day|daily|weekday|weekend|morning|evening|night|afternoon|"
                           + "|".join(WEEKDAYS) + r")s?\b", m.group(1)):
        part = m.group(1)
        if re.fullmatch(r"(second|minute|hour|week)", part):
            part = "1 " + part
        secs = parse_duration(part)
        if secs < 60:
            raise ValueError("Routines can't run more often than once a minute.")
        return Schedule("interval", interval=secs, text=raw)

    days: list[int] | None = None
    if re.search(r"\bweekdays?\b", t):
        days = [0, 1, 2, 3, 4]
    elif re.search(r"\bweekends?\b", t):
        days = [5, 6]
    elif re.search(r"\b(every ?day|daily|each day|every (morning|evening|night|afternoon))\b", t) or re.search(r"\bnightly\b", t):
        days = list(range(7))
    else:
        found = [WEEKDAYS[w] for w in re.findall(r"\b(" + "|".join(sorted(WEEKDAYS, key=len, reverse=True)) + r")s?\b", t)]
        if found and re.search(r"\b(every|each|on)\b", t) or len(set(found)) > 1:
            days = sorted(set(found))

    times: list[tuple[int, int]] = []
    for chunk in re.split(r"\band\b|,", t):
        hm = _clock(chunk.strip() if "at" in chunk else "at " + chunk.strip()) if re.search(r"\d|noon|midnight", chunk) else None
        if hm:
            times.append(hm)
    if times and re.search(r"\b(evening|night|afternoon|tonight|pm)\b", t) and not re.search(r"\bam\b", t):
        times = [(h + 12, m) if h < 12 else (h, m) for h, m in times]
    if not times:
        for word, hm in PARTS_OF_DAY.items():
            if re.search(rf"\b{word}\b", t):
                times.append(hm)
                break
    if days is not None:
        if not times:
            times = [(9, 0)]
        return Schedule("weekly", days=days, times=sorted(set(times)), text=raw)

    # one-shot
    try:
        dt = parse_when(raw, now)
    except ValueError:
        raise ValueError(f"Could not understand the schedule '{text}'. Try 'every weekday at 9:00' or 'every 30 minutes'.") from None
    return Schedule("once", at=dt.timestamp(), text=raw)
