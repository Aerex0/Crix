from __future__ import annotations

import ast
from pathlib import Path

from incanta.ui import companion as c
from incanta.ui.companion import CompanionModel, Flight, Monitor, layout_pill, monitor_at, to_local

LEFT = Monitor("eDP-1", 0, 0, 1920, 1080, 1.0)
RIGHT = Monitor("DP-1", 1920, -200, 1280, 720, 2.0)  # 2560x1440 panel at scale 2, offset up


def model():
    return CompanionModel(monitors=[LEFT, RIGHT])


def test_module_is_stdlib_only():
    """The overlay imports this under the system python: no Incanta or third-party imports."""
    tree = ast.parse(Path(c.__file__).read_text())
    mods = {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    mods |= {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert mods <= {"__future__", "math", "dataclasses", "typing"}


def test_monitor_mapping():
    assert monitor_at(100, 100, [LEFT, RIGHT]) is LEFT
    assert monitor_at(2000, -100, [LEFT, RIGHT]) is RIGHT
    assert monitor_at(5000, 0, [LEFT, RIGHT]) is RIGHT  # off the edge: nearest
    assert to_local(2000, -100, RIGHT) == (80, 100)
    assert c.from_physical(1920 + 160, 0, [LEFT, RIGHT]) == (2000, -100)


def test_flight_eases_and_lands():
    f = Flight(0, 0, 400, 0, t0=10.0)
    assert 0.12 <= f.duration <= 0.42
    assert f.position(10.0) == (0, 0)
    mid = f.position(10.0 + f.duration / 2)[0]
    assert mid > 200  # ease-out: past halfway at half time
    assert f.position(10.0 + f.duration) == (400, 0) and f.done(10.0 + f.duration)


def test_move_event_flies_with_trail_then_trail_fades():
    m = model()
    assert m.apply({"kind": "companion_move", "x": 500, "y": 300, "label": "Send"}, 1.0)
    assert m.label == "Send" and m.state == "working" and m.cursor_visible(1.0)
    m.apply({"kind": "companion_move", "x": 900, "y": 300}, 2.0)
    for i in range(10):
        m.tick(2.0 + i * 0.03)
    assert len(m.trail) >= 3
    alphas = [a for _, _, a in m.trail_points(2.27)]
    assert alphas == sorted(alphas)  # newest is brightest
    m.tick(3.0)
    assert m.trail == [] and m.flight is None and m.position(3.0) == (900, 300)


def test_states_from_runtime_and_companion_events():
    m = model()
    m.apply({"kind": "state", "state": "listening"}, 0)
    assert m.state == "listening"
    m.apply({"kind": "level", "level": 3}, 0)
    assert m.level == 1.0
    m.apply({"kind": "state", "state": "acting"}, 0)
    assert m.state == "working"
    m.apply({"kind": "companion", "state": "error", "label": "no stop key"}, 0)
    assert m.state == "error" and m.label == "no stop key"
    m.apply({"kind": "companion", "state": "bogus"}, 0)
    assert m.state == "error"


def test_kill_switch_pauses_and_idle_does_not_unpause():
    m = model()
    m.apply({"kind": "confirm_countdown", "id": "c1", "prompt": "Send", "seconds": 3}, 0)
    m.apply({"kind": "kill_switch", "reason": "Esc"}, 1)
    assert m.state == "paused" and m.countdown is None and m.label == "Stopped"
    m.apply({"kind": "state", "state": "idle"}, 2)
    assert m.state == "paused"
    m.apply({"kind": "state", "state": "listening"}, 3)
    assert m.state == "listening"


def test_ink_ops_and_clear():
    m = model()
    assert m.apply({"kind": "ink", "op": "circle", "x": 300, "y": 300, "r": 40, "label": "here"}, 0)
    assert m.ink[0].bounds() == (260, 260, 80, 80)
    m.apply({"kind": "ink", "op": "arrow", "x": 0, "y": 0, "x2": 200, "y2": 100}, 0)
    assert m.position(5) == (200, 100)  # pointing moves the companion to the arrow head
    m.apply({"kind": "ink", "op": "highlight", "x": 10, "y": 10, "w": 100, "h": 20, "ttl": 1}, 0)
    assert not m.apply({"kind": "ink", "op": "explode", "x": 1, "y": 1}, 0)
    assert not m.apply({"kind": "ink", "op": "point", "x": "nan?"}, 0)
    assert len(m.ink) == 3
    m.tick(2.0)
    assert len(m.ink) == 2  # the 1 s highlight faded out
    assert m.apply({"kind": "ink", "op": "clear"}, 2.0) and m.ink == []


def test_ink_fades_in_and_out():
    i = c.Ink("point", 0, 0, t0=0, ttl=2)
    assert i.alpha(0) == 0 and i.alpha(0.5) == 1 and 0 < i.alpha(1.8) < 1 and i.alpha(2.1) == 0


def test_countdown_pill_layout_and_hits():
    m = model()
    m.apply({"kind": "companion_move", "x": 960, "y": 500}, 0)
    m.apply({"kind": "confirm_countdown", "id": "c7", "prompt": "Pressing Send", "seconds": 3}, 0)
    cd = m.countdown
    assert cd.remaining(1.0) == 2.0 and abs(cd.fraction_left(1.5) - 0.5) < 1e-9
    pill = m.pill_layout(LEFT)
    assert pill is not None and m.pill_layout(RIGHT) is None
    assert pill.y > 500  # below the target
    assert pill.hit(pill.now[0] + 2, pill.now[1] + 2) == "now"
    assert pill.hit(pill.cancel[0] + 2, pill.cancel[1] + 2) == "cancel"
    assert pill.hit(pill.x + 5, pill.y + 5) is None
    assert m.input_rects(LEFT) == [pill.rect] and m.input_rects(RIGHT) == []
    m.apply({"kind": "confirm_result", "id": "other"}, 1)
    assert m.countdown is not None
    m.apply({"kind": "confirm_result", "id": "c7"}, 1)
    assert m.countdown is None and m.input_rects(LEFT) == []


def test_pill_stays_on_screen_near_edges():
    p = layout_pill(LEFT, (1915, 1075))
    x, y, w, h = p.rect
    assert 0 <= x and x + w <= LEFT.width and 0 <= y and y + h <= LEFT.height
    assert p.y < 1075  # no room below: goes above
    top = layout_pill(LEFT, None)
    assert top.y == 48


def test_countdown_expires_after_a_grace():
    m = model()
    m.apply({"kind": "confirm_countdown", "id": "c1", "prompt": "x", "seconds": 1}, 0)
    m.tick(1.2)
    assert m.countdown is not None
    m.tick(1.7)
    assert m.countdown is None


def test_idle_companion_hides_after_a_while():
    m = model()
    m.apply({"kind": "companion_move", "x": 10, "y": 10}, 0)
    m.apply({"kind": "companion", "state": "done"}, 0)
    assert m.cursor_visible(1.0)
    assert not m.cursor_visible(10.0)
    assert not m.animating(10.0)


def test_overlay_command_can_drop_the_companion(monkeypatch):
    from incanta.ui import overlay

    cmd = overlay.build_command("http://x", python="/usr/bin/python3", extra=["--no-companion"])
    assert cmd[-1] == "--no-companion"
    launched = []
    monkeypatch.setattr(overlay, "_settings", lambda: {"_port": 7777, "companion": False})
    monkeypatch.setattr(overlay, "find_python", lambda p=None: "/usr/bin/python3")
    monkeypatch.setattr(overlay.subprocess, "Popen", lambda cmd, **kw: launched.append(cmd))
    overlay.spawn()
    assert "--no-companion" in launched[0]
