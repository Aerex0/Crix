"""`incanta capture`: check, grant and measure the screen frame ring.

    incanta capture --probe        read-only: session, backends, portal facts (default)
    incanta capture --bench 10     run the ring for 10 s and report per-frame cost and CPU
    incanta capture --grant        show the share dialog once and store the restore token
    incanta capture --revoke       forget the stored token
    add --json for machine-readable output
"""

from __future__ import annotations

import argparse
import json
import shutil
import time
from typing import Any

from incanta.perception.capture.backends import BackendError


def _probe() -> dict[str, Any]:
    from incanta.perception.capture import backends, portal
    from incanta.perception.capture.service import cfg, portal_ready

    info: dict[str, Any] = {
        "session": backends.session_kind(),
        "portal_ready": portal_ready(),
        "token_file": str(portal.TokenStore().path),
        "order": backends.candidates(str(cfg("capture.backend", "auto")), portal_ready()),
        "grim": bool(shutil.which("grim")),
        "helper": portal.probe(str(cfg("capture.python", "") or "")),
    }
    if info["grim"]:
        b = backends.GrimBackend(thumb_width=int(cfg("capture.thumb_width", 320)))
        try:
            b.start()
            t0 = time.perf_counter()
            b.thumb()
            info["grim_tick_ms"] = round(1000 * (time.perf_counter() - t0), 1)
        except Exception as e:  # noqa: BLE001
            info["grim_error"] = str(e)
    return info


def _bench(seconds: float, backend: str | None) -> dict[str, Any]:
    from incanta.perception.capture import model_frame_sync
    from incanta.perception.capture.service import build_ring, get_ring, make_backend, set_ring, stop_ring

    if backend:
        ring = build_ring(make_backend(backend)).start()
        set_ring(ring)  # so the model frame below uses this ring instead of starting another
    else:
        ring = get_ring(None)
        if ring is None:
            return {"error": "no capture backend could start (see --probe)"}
    try:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            ring.touch()
            time.sleep(0.25)
        stats = ring.stats()
        t0 = time.perf_counter()
        frame = model_frame_sync(None, "window")
        stats["model_frame_ms"] = round(1000 * (time.perf_counter() - t0), 1)
        stats["model_frame"] = {"size": [frame.width, frame.height], "bytes": len(frame.jpeg),
                                "scale": round(frame.scale, 4), "origin": list(frame.origin)}
        return stats
    finally:
        ring.stop()
        stop_ring()


def first_grab(backend: Any, wait_s: float = 10.0, poll_s: float = 0.2) -> Any:
    """Grab once the stream has delivered its first frame.

    Right after the share dialog closes, PipeWire may not have sent a frame yet,
    so an immediate grab can fail even though sharing worked.
    """
    deadline = time.monotonic() + wait_s
    while True:
        try:
            return backend.grab()
        except BackendError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(poll_s)


def _grant() -> dict[str, Any]:
    from incanta.perception.capture.portal import PortalBackend, TokenStore
    from incanta.perception.capture.service import cfg

    backend = PortalBackend(thumb_width=int(cfg("capture.thumb_width", 320)), fps=float(cfg("capture.fps", 4.0)),
                            interactive=True, python=str(cfg("capture.python", "") or ""))
    backend.start()
    try:
        t0 = time.monotonic()
        grab = first_grab(backend)
        return {"granted": TokenStore().load() is not None, "stream": backend.stream,
                "frame": [grab.image.width, grab.image.height], "first_grab_ms": round(1000 * (time.monotonic() - t0), 1)}
    finally:
        backend.stop()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="incanta capture", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--probe", action="store_true", help="read-only checks (default)")
    ap.add_argument("--bench", type=float, metavar="SECONDS", help="run the ring and measure")
    ap.add_argument("--backend", choices=["portal", "grim", "x11"], help="force a backend for --bench")
    ap.add_argument("--grant", action="store_true", help="ask for screen sharing once (opens the share dialog)")
    ap.add_argument("--revoke", action="store_true", help="forget the stored restore token")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if args.revoke:
        from incanta.perception.capture.portal import TokenStore

        TokenStore().clear()
        out: dict[str, Any] = {"revoked": True}
    elif args.grant:
        try:
            out = _grant()
        except Exception as e:  # noqa: BLE001
            out = {"granted": False, "error": str(e)}
    elif args.bench:
        out = _bench(args.bench, args.backend)
    else:
        out = _probe()

    if args.json:
        print(json.dumps(out, indent=2, default=str))
    else:
        for k, v in out.items():
            print(f"{k:>16}: {json.dumps(v, default=str) if isinstance(v, (dict, list)) else v}")
    return 1 if "error" in out and len(out) == 1 else 0
