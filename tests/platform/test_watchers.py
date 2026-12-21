import asyncio
from datetime import datetime, timedelta

from incanta.core.events import BUS
from incanta.skills import routines
from incanta.watchers import reminders as rem
from incanta.watchers.notifications import is_important, parse_dbus_monitor, spoken

DBUS = '''signal time=1.0 sender=org.freedesktop.DBus -> destination=:1.9 serial=2 path=/org/freedesktop/DBus; interface=org.freedesktop.DBus; member=NameAcquired
   string ":1.9"
method call time=1734000000.1 sender=:1.50 -> destination=:1.20 serial=7 path=/org/freedesktop/Notifications; interface=org.freedesktop.Notifications; member=Notify
   string "Slack"
   uint32 0
   string "slack"
   string "Priya"
   string "can you review my PR?
it's small"
   array [
      string "default"
      string "Open"
   ]
   array [
      dict entry(
         string "urgency"
         variant             byte 1
      )
      dict entry(
         string "desktop-entry"
         variant             string "slack"
      )
   ]
   int32 -1
method call time=1734000001.1 sender=:1.51 -> destination=:1.20 serial=8 path=/org/freedesktop/Notifications; interface=org.freedesktop.Notifications; member=Notify
   string "Battery"
   uint32 0
   string ""
   string "Battery critical"
   string "5% left"
   array [
   ]
   array [
      dict entry(
         string "urgency"
         variant             byte 2
      )
   ]
   int32 -1
'''


def test_parse_dbus_monitor():
    ns = list(parse_dbus_monitor(DBUS.splitlines(True)))
    assert len(ns) == 2
    assert ns[0]["app"] == "Slack" and ns[0]["summary"] == "Priya"
    assert ns[0]["body"] == "can you review my PR?\nit's small"
    assert ns[0]["urgency"] == 1 and ns[0]["actions"] == ["Open"]
    assert ns[1]["urgency"] == 2


def test_notification_filter():
    from incanta.config import get_config

    cfg = get_config()
    ns = list(parse_dbus_monitor(DBUS.splitlines(True)))
    assert not is_important(ns[0], cfg)      # normal urgency, not allow-listed
    assert is_important(ns[1], cfg)          # critical
    cfg.set("watchers.notifications.apps", ["slack"])
    assert is_important(ns[0], cfg)
    assert spoken(ns[0]).startswith("Slack: Priya. can you review")


async def test_reminders_persist_and_fire():
    store = rem.ReminderStore()
    past = datetime.now() - timedelta(seconds=1)
    store.add("stretch", past)
    store.add("later", datetime.now() + timedelta(hours=2))
    assert len(rem.ReminderStore().load()) == 2  # persisted on disk

    heard: list[str] = []
    events: list[dict] = []
    unsub = BUS.subscribe(lambda e: events.append(e.data), {"notify"})

    async def announce(text):
        heard.append(text)

    task = rem.ensure_running(announce)
    try:
        for _ in range(50):
            if heard:
                break
            await asyncio.sleep(0.05)
    finally:
        rem.stop()
        unsub()
        task.cancel()
    assert heard == ["Reminder: stretch"]
    assert events and events[0]["body"] == "Reminder: stretch"
    assert [r.text for r in rem.list_all()] == ["later"]
    assert [r.text for r in store.remove("later")] == ["later"]


async def test_reminder_tools(ctx):
    import incanta.tools.reminders  # noqa: F401
    from incanta.core.tools import REGISTRY

    r = await REGISTRY.call("set_timer", {"duration": "5 minutes", "label": "pasta"}, ctx)
    assert r.ok and "5 minutes" in r.output
    r = await REGISTRY.call("set_reminder", {"text": "call mom", "when": "tomorrow at 9am"}, ctx)
    assert r.ok and "tomorrow at 9 AM" in r.output
    r = await REGISTRY.call("list_reminders", {}, ctx)
    assert "pasta" in r.output and "call mom" in r.output
    r = await REGISTRY.call("cancel_reminder", {"which": "mom"}, ctx)
    assert "call mom" in r.output
    rem.stop()


async def test_process_watch_announces():
    from incanta.watchers import system

    proc = await asyncio.create_subprocess_exec("sleep", "0.3")
    heard: list[str] = []
    rem._announce = None
    unsub = BUS.subscribe(lambda e: heard.append(e.data["body"]), {"notify"})
    try:
        w = system.watch_process(str(proc.pid), interval=0.1)
        await proc.wait()
        await asyncio.wait_for(w.task, 3)
    finally:
        unsub()
    assert heard and "finished" in heard[0]


async def test_routines_add_and_due():
    r = await routines.add("briefing", "every weekday at 9:00", "run the morning-briefing skill")
    assert routines.load()[0].name == "briefing" and r.next_run > 0
    items = routines.load()
    wed_901 = datetime(2026, 12, 16, 9, 1)
    items[0].next_run = datetime(2026, 12, 16, 9, 0).timestamp()
    to_run, items = routines.due(wed_901, items)
    assert [x.name for x in to_run] == ["briefing"]
    assert datetime.fromtimestamp(items[0].next_run) == datetime(2026, 12, 17, 9, 0)
    # missed by hours (machine off): skipped, rescheduled
    items[0].next_run = datetime(2026, 12, 16, 9, 0).timestamp()
    to_run, items = routines.due(datetime(2026, 12, 16, 15, 0), items)
    assert to_run == []
    assert [x.name for x in routines.remove("briefing")] == ["briefing"]
