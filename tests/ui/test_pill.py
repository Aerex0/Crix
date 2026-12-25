from incanta.ui import pill


def test_labels_and_busy_states():
    assert pill.label_for("acting") == "Working"
    assert pill.label_for("idle") == ""
    assert pill.is_busy("thinking") and not pill.is_busy("idle") and not pill.is_busy("offline")


def test_short_single_line_replies_fit_in_the_pill():
    assert pill.fits_in_pill("It's 10:07 AM.")
    assert not pill.fits_in_pill("x" * 200)
    assert not pill.fits_in_pill("first line\nsecond line")


def test_default_placement_is_top_centre():
    p = pill.default_placement(1920)
    assert p.margins(200, 40, 1920, 1080) == (860, pill.TOP_GAP)


def test_growing_keeps_the_pill_centred():
    p = pill.default_placement(1920)
    narrow_left, _ = p.margins(100, 40, 1920, 1080)
    wide_left, _ = p.margins(500, 40, 1920, 1080)
    assert narrow_left + 50 == wide_left + 250


def test_dragging_moves_it_and_it_stays_on_screen():
    p = pill.default_placement(1920).moved(2000, 5000)
    assert p.margins(200, 40, 1920, 1080) == (1720, 1040)
    assert pill.Placement(-500, -500).margins(200, 40, 1920, 1080) == (0, 0)


def test_placement_round_trips_and_falls_back(tmp_path):
    path = tmp_path / "pill.json"
    assert pill.load_placement(1920, path) == pill.default_placement(1920)
    pill.save_placement(pill.Placement(300, 700), path)
    assert pill.load_placement(1920, path) == pill.Placement(300, 700)
    path.write_text("not json")
    assert pill.load_placement(1920, path) == pill.default_placement(1920)


def test_placement_remembers_its_monitor(tmp_path):
    path = tmp_path / "pill.json"
    placement = pill.Placement(300, 40).on_monitor("DELL U2720Q").moved(10, 0)
    pill.save_placement(placement, path)
    assert pill.load_placement(1920, path) == pill.Placement(310, 40, "DELL U2720Q")


def test_old_placement_files_without_a_monitor_still_load(tmp_path):
    path = tmp_path / "pill.json"
    path.write_text('{"center_x": 300, "top": 40}')
    assert pill.load_placement(1920, path).monitor == ""


def test_pick_monitor_falls_back_when_the_saved_one_is_unplugged():
    assert pill.pick_monitor("DELL U2720Q", ["eDP", "DELL U2720Q"]) == 1
    assert pill.pick_monitor("DELL U2720Q", ["eDP"]) == 0
    assert pill.pick_monitor("", ["eDP"]) == 0
