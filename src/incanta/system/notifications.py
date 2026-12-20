"""Desktop notifications (notify-send, gdbus fallback)."""

from __future__ import annotations

from incanta.system import _util
from incanta.system._util import CommandError


def notify(title: str, body: str = "", urgency: str = "normal", icon: str | None = None,
           timeout_ms: int | None = None, app_name: str = "Incanta") -> None:
    urgency = urgency if urgency in {"low", "normal", "critical"} else "normal"
    if _util.which("notify-send"):
        argv = ["notify-send", "-a", app_name, "-u", urgency]
        if icon:
            argv += ["-i", icon]
        if timeout_ms is not None:
            argv += ["-t", str(int(timeout_ms))]
        argv += ["--", title, body]
        _util.check(argv)
        return
    if _util.which("gdbus"):
        _util.check(["gdbus", "call", "--session", "--dest", "org.freedesktop.Notifications",
                     "--object-path", "/org/freedesktop/Notifications", "--method",
                     "org.freedesktop.Notifications.Notify", app_name, "0", icon or "", title, body, "[]",
                     "{}", str(timeout_ms if timeout_ms is not None else -1)])
        return
    raise CommandError("No way to show notifications (install libnotify).")
