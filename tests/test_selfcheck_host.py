import pytest
from megent.selfcheck import CheckContext, run_checks


@pytest.mark.hostsandbox
async def test_sandbox_exec_check_passes_on_mac(home, conn, settings, keychain):
    results = {r.name: r for r in await run_checks(CheckContext(home, conn, settings, keychain))}
    assert results["sandbox_exec"].ok is True
    assert "container_cli" not in results and "sandbox_image" not in results


async def test_missing_sandbox_exec_reported(home, conn, settings, keychain, monkeypatch):
    import megent.selfcheck as sc

    monkeypatch.setattr(sc, "SANDBOX_EXEC", "/nonexistent/sandbox-exec")
    results = {r.name: r for r in await run_checks(CheckContext(home, conn, settings, keychain))}
    assert results["sandbox_exec"].ok is False and results["sandbox_exec"].text_key == "health.sandbox_exec_missing"


async def test_unreadable_folder_reported(home, conn, settings, keychain, monkeypatch, tmp_path):
    import megent.hostrun.folders as f

    d = tmp_path / "Documents"
    d.mkdir()
    settings.set("files.folders", [{"path": str(d), "drawer": "work", "access": "read"}])
    monkeypatch.setattr(f, "readable", lambda p: "denied")
    results = {r.name: r for r in await run_checks(CheckContext(home, conn, settings, keychain))}
    assert results["host_folders"].ok is False and results["host_folders"].text_key == "health.folder_unreadable"
