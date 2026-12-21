"""Continuous screen frames with a change gate.

Instead of one full screenshot per agent step, a background loop keeps a ring
of the last few frames and knows, at any moment, whether and when the screen
last changed:

  ring = get_ring(ctx)                         # starts lazily; None if no backend
  ring.latest()                                # newest Frame (≤2 s old while running)
  ring.latest_change_after(t)                  # did the screen react after input at t?
  await ring.wait_change_after(t, timeout=1)   # ...or wait for it
  frame = await model_frame(ctx)               # focused window, ≤1280 px JPEG q70

Backends, best first: the ScreenCast portal stream (near-free, granted once
with ``incanta capture --grant``), ``grim`` polling on wlroots, the X11 root
window. Config lives in ``[capture]``; ``incanta capture --probe`` checks the
setup without opening anything.
"""

from __future__ import annotations

import os
import shutil

from incanta.perception.capture.frame import Frame, Grab, Thumb
from incanta.perception.capture.model import model_frame, model_frame_sync, resolve_crop
from incanta.perception.capture.ring import FrameRing, RingConfig
from incanta.perception.capture.service import current_ring, get_ring, portal_ready, set_ring, stop_ring


def doctor_checks() -> list[tuple[bool, str, str]]:
    """``(ok, message, fix)`` rows for ``incanta doctor``. Cheap and read-only:
    no portal session is created and no dialog can appear."""
    from incanta.perception.capture import backends, portal
    from incanta.perception.capture.service import cfg

    rows: list[tuple[bool, str, str]] = []
    if not cfg("capture.enabled", True):
        return [(True, "screen capture ring disabled (capture.enabled = false)", "")]
    kind = backends.session_kind()
    wayland = bool(os.environ.get("WAYLAND_DISPLAY"))
    if wayland and str(cfg("capture.portal", "auto")).lower() != "never":
        py = portal.find_python(str(cfg("capture.python", "") or ""))
        if py is None:
            rows.append((False, "screen stream: no system Python with GStreamer pipewiresrc",
                         "install python-gobject and gst-plugin-pipewire (apt: python3-gi gstreamer1.0-pipewire)"))
        elif portal_ready():
            rows.append((True, f"screen stream granted (portal + PipeWire via {py})", ""))
        else:
            rows.append((False, "screen stream not granted yet: capture falls back to polling",
                         "run `incanta capture --grant` once and allow sharing (keep the 'remember' option on)"))
    if kind in ("wlroots", "wayland"):
        ok = shutil.which("grim") is not None
        rows.append((ok, "grim polling fallback " + ("available" if ok else "missing"), "" if ok else "install grim"))
    elif kind == "x11":
        rows.append((bool(os.environ.get("DISPLAY")), "X11 root-window capture", ""))
    else:
        if not portal_ready():
            rows.append((False, f"no silent capture on {kind} Wayland without the portal grant",
                         "run `incanta capture --grant` once"))
    return rows


__all__ = [
    "Frame", "FrameRing", "Grab", "RingConfig", "Thumb", "current_ring", "doctor_checks", "get_ring",
    "model_frame", "model_frame_sync", "portal_ready", "resolve_crop", "set_ring", "stop_ring",
]
