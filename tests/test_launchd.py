import plistlib
from megent.cli import render_plists


def test_render_four_valid_plists_without_container():
    out = render_plists("/Users/someone/megent/.venv/bin/megentctl", "/Users/someone/Library/Logs/MEgent", "/Applications/MEgent.app")
    assert set(out) == {"com.megent.control", "com.megent.watchdog", "com.megent.client"}
    control = plistlib.loads(out["com.megent.control"].encode())
    assert control["ProgramArguments"] == ["/Users/someone/megent/.venv/bin/megentctl", "run"]
    assert control["KeepAlive"] == {"SuccessfulExit": False} and control["RunAtLoad"] is True
    watchdog = plistlib.loads(out["com.megent.watchdog"].encode())
    assert watchdog["StartInterval"] == 30 and watchdog["ProgramArguments"][-1] == "watchdog"
    for job in (control, watchdog):
        env = job["EnvironmentVariables"]
        assert "MEGENT_CONTAINER_BIN" not in env
        assert "/opt/homebrew/bin" in env["PATH"].split(":")
    client = plistlib.loads(out["com.megent.client"].encode())
    assert client["ProgramArguments"] == ["/usr/bin/open", "-a", "/Applications/MEgent.app"]
    assert all("{{" not in text and "CONTAINER" not in text for text in out.values())


def test_install_dry_run_writes_nothing(tmp_path, monkeypatch, capsys):
    from megent import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("shutil.which", lambda n: f"/x/{n}")
    assert cli.main(["install-launchd", "--app", "/Applications/MEgent.app", "--dry-run"]) == 0
    assert not (tmp_path / "Library" / "LaunchAgents").exists()
    out = capsys.readouterr().out
    assert "com.megent.watchdog" in out and "CONTAINER" not in out


def test_paths_with_xml_characters_are_escaped():
    out = render_plists("/Users/a&b/<x>/megentctl", "/L", "/Apps/R&D.app")
    assert plistlib.loads(out["com.megent.control"].encode())["ProgramArguments"][0] == "/Users/a&b/<x>/megentctl"
    assert plistlib.loads(out["com.megent.client"].encode())["ProgramArguments"][-1] == "/Apps/R&D.app"


def test_install_retries_a_bootstrap_that_fails_right_after_bootout(tmp_path, monkeypatch):
    import subprocess
    from megent import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MEGENT_HOME", str(tmp_path / "mg"))
    monkeypatch.setattr("shutil.which", lambda n: f"/x/{n}")
    monkeypatch.setattr(cli, "BOOTSTRAP_RETRY_S", 0)
    calls, failed_once = [], set()

    def fake_run(argv, **kw):
        calls.append(argv)
        if argv[1] == "bootstrap" and argv[-1] not in failed_once:
            failed_once.add(argv[-1])
            return subprocess.CompletedProcess(argv, 5, "", "Bootstrap failed: 5: Input/output error")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert cli.main(["install-launchd", "--app", "/Applications/MEgent.app"]) == 0
    assert sum(1 for c in calls if c[1] == "bootstrap") == 2 * (len(cli.LAUNCHD_LABELS) - 1)
