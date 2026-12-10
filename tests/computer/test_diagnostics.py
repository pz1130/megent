import json
import plistlib

import pytest

from megent import cli
from megent.computer import diagnostics
from megent.computer.api import HelperError, HelperInfo


@pytest.mark.parametrize("input_monitoring,expected", [(True, True), (False, False), (None, False)])
async def test_doctor_does_not_acquire_or_mutate_helper(tmp_path, monkeypatch, input_monitoring, expected):
    calls = []

    class ReadOnlyHelper:
        def __init__(self, path, timeout):
            calls.append(("connect", path))

        async def ping(self):
            calls.append("ping")
            return HelperInfo("ocu-native-1", "instance", 1440, 900, 2, True, True, input_monitoring)

        async def aclose(self):
            calls.append("close")

    monkeypatch.setattr(diagnostics, "HelperComputer", ReadOnlyHelper)
    result = await diagnostics.diagnose(tmp_path / "c.sock")
    assert result["ok"] is expected
    assert calls == [("connect", tmp_path / "c.sock"), "ping", "close"]


async def test_doctor_closes_transport_on_failure(tmp_path, monkeypatch):
    closed = []

    class Down:
        def __init__(self, *a, **kw): pass
        async def ping(self): raise HelperError("down", "no socket")
        async def aclose(self): closed.append(True)

    monkeypatch.setattr(diagnostics, "HelperComputer", Down)
    result = await diagnostics.diagnose(tmp_path / "c.sock")
    assert not result["ok"] and result["error"] == "down"
    assert closed == [True]


def test_computer_doctor_cli_returns_failure_in_json(tmp_path, monkeypatch, capsys):
    async def missing(path): return {"ok": False, "error": "down", "socket": str(path)}
    monkeypatch.setattr(diagnostics, "diagnose", missing)
    assert cli.main(["computer", "doctor", "--json", "--socket", str(tmp_path / "x")]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "down"


def test_native_helper_launchd_is_opt_in_and_gui_only():
    plists = cli.render_plists("/m", "/logs", "/MEgent.app", "/R&D/MEgentComputer.app", "/run/c.sock")
    job = plistlib.loads(plists["com.megent.computer"].encode())
    assert job["LimitLoadToSessionType"] == "Aqua"
    assert job["ProgramArguments"] == ["/R&D/MEgentComputer.app/Contents/MacOS/MEgentComputer", "--socket", "/run/c.sock"]
    assert "com.megent.computer" not in cli.render_plists("/m", "/logs", "/MEgent.app")


def test_serve_missing_app_reports_build_instruction(tmp_path, capsys):
    assert cli.main(["computer", "serve", "--app", str(tmp_path / "missing.app")]) == 1
    assert "build_computer.sh" in capsys.readouterr().err
