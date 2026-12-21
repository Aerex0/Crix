from incanta.brain.grounding import contradiction, path_claims, strip_cwd


def test_path_claims_use_the_last_segment():
    assert path_claims("Opened ~/Documents/projects and /etc/hosts.") == ["projects", "hosts"]
    assert path_claims("Opened the Documents folder") == []


def test_contradiction_looks_at_title_and_elements():
    assert contradiction("Now in ~/Documents/projects", "projects - Thunar", []) is None
    assert contradiction("Now in ~/Documents/projects", "Home", ["Projects"]) is None
    note = contradiction("Now in ~/Documents/projects", "Home", ["Music"])
    assert note and '"projects"' in note and '"Home"' in note


def test_strip_cwd_removes_the_working_directory_in_both_forms(monkeypatch):
    monkeypatch.setenv("HOME", "/home/u")
    assert strip_cwd("in ~/code/app now", cwd="/home/u/code/app") == "in now"
    assert strip_cwd("in /home/u/code/app now", cwd="/home/u/code/app") == "in now"
