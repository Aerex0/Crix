from incanta import service


def test_unit_runs_incanta_with_the_given_arguments():
    text = service.unit_text("/venv/bin/incanta", ["--no-mic"])
    assert "ExecStart=/venv/bin/incanta run --no-mic" in text
    assert "WantedBy=graphical-session.target" in text


def test_install_writes_the_unit_and_enables_it(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(service, "_systemctl", lambda *a: calls.append(a) or 0)
    assert service.install(no_mic=False, unit_dir=tmp_path) == 0
    text = (tmp_path / service.UNIT).read_text()
    assert f"ExecStart={service.incanta_executable()} run\n" in text
    assert ("enable", "--now", service.UNIT) in calls
