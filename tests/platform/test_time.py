from datetime import datetime

import pytest

from incanta.skills.schedule import parse_schedule
from incanta.watchers.timeparse import parse_duration, parse_when

NOW = datetime(2026, 12, 16, 10, 0)  # a Wednesday


@pytest.mark.parametrize("text,secs", [
    ("5 minutes", 300), ("1h30m", 5400), ("90 seconds", 90), ("half an hour", 1800),
    ("an hour and a half", 5400), ("two hours", 7200), ("10", 600), ("2:30", 150),
    ("twenty-five minutes", 1500), ("1.5 hours", 5400),
])
def test_durations(text, secs):
    assert parse_duration(text) == secs


@pytest.mark.parametrize("text,expected", [
    ("in 10 minutes", datetime(2026, 12, 16, 10, 10)),
    ("in an hour", datetime(2026, 12, 16, 11, 0)),
    ("at 5pm", datetime(2026, 12, 16, 17, 0)),
    ("at 17:30", datetime(2026, 12, 16, 17, 30)),
    ("at 9", datetime(2026, 12, 16, 21, 0)),          # 9 already passed today -> 9pm
    ("at 9am", datetime(2026, 12, 17, 9, 0)),
    ("tomorrow at 9", datetime(2026, 12, 17, 9, 0)),
    ("tomorrow morning", datetime(2026, 12, 17, 9, 0)),
    ("tonight", datetime(2026, 12, 16, 20, 0)),
    ("friday 3pm", datetime(2026, 12, 18, 15, 0)),
    ("next wednesday at noon", datetime(2026, 12, 23, 12, 0)),
    ("wednesday at 8am", datetime(2026, 12, 23, 8, 0)),
    ("20 minutes from now", datetime(2026, 12, 16, 10, 20)),
    ("2026-12-25 08:00", datetime(2026, 12, 25, 8, 0)),
])
def test_when(text, expected):
    assert parse_when(text, NOW) == expected


def test_when_garbage():
    with pytest.raises(ValueError):
        parse_when("whenever you feel like it", NOW)


@pytest.mark.parametrize("text,first", [
    ("every weekday at 9:00", datetime(2026, 12, 17, 9, 0)),
    ("weekdays at 9am", datetime(2026, 12, 17, 9, 0)),
    ("every day at 10:30", datetime(2026, 12, 16, 10, 30)),
    ("daily at 8", datetime(2026, 12, 17, 8, 0)),
    ("every 30 minutes", datetime(2026, 12, 16, 10, 30)),
    ("every hour", datetime(2026, 12, 16, 11, 0)),
    ("every monday and friday at 18:00", datetime(2026, 12, 18, 18, 0)),
    ("every weekend at 10", datetime(2026, 12, 19, 10, 0)),
    ("every evening at 7", datetime(2026, 12, 16, 19, 0)),
    ("every morning", datetime(2026, 12, 17, 9, 0)),
    ("on tuesdays at 5pm", datetime(2026, 12, 22, 17, 0)),
    ("at 17:30", datetime(2026, 12, 16, 17, 30)),
    ("0 9 * * 1-5", datetime(2026, 12, 17, 9, 0)),
])
def test_schedules(text, first):
    s = parse_schedule(text, NOW)
    assert s.next_run(NOW) == first, s.describe()


def test_schedule_describe_and_errors():
    assert parse_schedule("every weekday at 9:00").describe() == "weekdays at 09:00"
    assert parse_schedule("every 2 hours").describe() == "every 2 hours"
    with pytest.raises(ValueError):
        parse_schedule("every 10 seconds")
    with pytest.raises(ValueError):
        parse_schedule("sometimes maybe")
