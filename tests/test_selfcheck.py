import asyncio
import json
import sqlite3
import pytest

from megent.selfcheck import CheckContext, CheckLoop, MIN_FREE_BYTES, run_checks
from tests.fakes import FakeKeychain


def by_name(results):
    return {r.name: r for r in results}


@pytest.fixture
def ctx_factory(home, conn, settings, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name, path=None: "/opt/homebrew/bin/rg")

    def make(keychain=None, slots=True):
        if slots:
            settings.set(
                "models.providers",
                [{"id": "anthropic", "kind": "anthropic", "context_size": 200000, "base_url": None}],
            )
            settings.set("models.slots", {"work": {"provider": "anthropic", "model": "m"}, "background": None, "screen": None})
        return CheckContext(home, conn, settings, keychain or FakeKeychain({"model:anthropic": "k" * 20}))

    return make


async def test_all_ok(ctx_factory):
    results = await run_checks(ctx_factory())
    assert [r.name for r in results] == [
        "sandbox_exec",
        "ripgrep",
        "host_folders",
        "sqlite",
        "sqlite_fts5_secure",
        "disk_space",
        "models",
        "computer",
        "keychain",
        "skills",
        "connectors_remote",
    ]
    assert all(r.ok for r in results)


async def test_keychain_locked_reported(ctx_factory):
    r = by_name(await run_checks(ctx_factory(keychain=FakeKeychain(locked=True))))["keychain"]
    assert not r.ok and r.text_key == "health.keychain_locked"


async def test_missing_key_named(ctx_factory):
    r = by_name(await run_checks(ctx_factory(keychain=FakeKeychain())))["keychain"]
    assert r.text_key == "health.key_missing" and r.params == {"name": "model:anthropic"}


async def test_models_unset(ctx_factory):
    assert by_name(await run_checks(ctx_factory(slots=False)))["models"].text_key == "health.models_unset"


async def test_model_slot_pointing_to_missing_provider(ctx_factory, settings):
    ctx = ctx_factory()
    settings.set("models.slots", {"work": {"provider": "gone", "model": "m1"}, "background": None, "screen": None})
    r = by_name(await run_checks(ctx))["models"]
    assert not r.ok and r.text_key == "health.provider_missing" and r.params == {"id": "gone"}


async def test_disk_low(ctx_factory, monkeypatch):
    monkeypatch.setattr("shutil.disk_usage", lambda p: type("U", (), {"free": MIN_FREE_BYTES - 1})())
    assert by_name(await run_checks(ctx_factory()))["disk_space"].text_key == "health.disk_low"


async def test_ripgrep_missing(ctx_factory, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name, path=None: None)
    r = by_name(await run_checks(ctx_factory()))["ripgrep"]
    assert not r.ok and r.text_key == "health.ripgrep_missing"


def test_doctor_reports_keychain_locked(home, monkeypatch, capsys):
    from megent import cli

    async def fake_checks(ctx):
        from megent.selfcheck import CheckResult

        return [CheckResult("keychain", False, "health.keychain_locked", {})]

    monkeypatch.setattr(cli, "run_checks", fake_checks)
    code = cli.main(["doctor", "--json"])
    items = {i["name"]: i for i in json.loads(capsys.readouterr().out)}
    assert code == 1 and items["keychain"]["text_key"] == "health.keychain_locked"
    assert items["keychain"]["text"].startswith("钥匙串要你在 Mac mini 上点")
    assert "service_running" in items


async def test_recheck_runs_now_and_coalesces():
    runs, gate = [], asyncio.Event()

    async def run():
        runs.append(1)
        await gate.wait()
        return []

    loop = CheckLoop(run, lambda r: None, interval_s=600)
    task = asyncio.create_task(loop.run_forever())
    await asyncio.sleep(0.05)
    assert len(runs) == 1
    loop.request()
    loop.request()
    loop.request()
    gate.set()
    await asyncio.sleep(0.05)
    assert len(runs) == 2
    await asyncio.sleep(0.05)
    assert len(runs) == 2
    loop.request()
    await asyncio.sleep(0.05)
    assert len(runs) == 3
    task.cancel()


async def test_check_loop_keeps_going_after_an_error():
    runs = []

    async def run():
        runs.append(1)
        if len(runs) == 1:
            raise RuntimeError("boom")
        return []

    task = asyncio.create_task(CheckLoop(run, lambda r: None, interval_s=0.05).run_forever())
    await asyncio.sleep(0.2)
    task.cancel()
    assert len(runs) >= 3


async def test_one_check_crashing_still_reports_every_row(ctx_factory, monkeypatch):
    def boom(p):
        raise OSError("disk gone")

    monkeypatch.setattr("shutil.disk_usage", boom)
    res = await run_checks(ctx_factory())
    assert [r.name for r in res] == [
        "sandbox_exec",
        "ripgrep",
        "host_folders",
        "sqlite",
        "sqlite_fts5_secure",
        "disk_space",
        "models",
        "computer",
        "keychain",
        "skills",
        "connectors_remote",
    ]
    d = by_name(res)["disk_space"]
    assert not d.ok and d.text_key == "health.check_failed" and d.params == {"name": "disk_space", "error": "OSError"}
    assert by_name(res)["keychain"].ok


async def test_fts5_secure_delete_check(ctx_factory, monkeypatch):
    from megent import selfcheck

    assert by_name(await run_checks(ctx_factory()))["sqlite_fts5_secure"].ok

    def broken():
        raise sqlite3.OperationalError("unknown special query: secure-delete")

    monkeypatch.setattr(selfcheck, "_fts5_secure_delete", broken)
    r = by_name(await run_checks(ctx_factory()))["sqlite_fts5_secure"]
    assert not r.ok and r.text_key == "health.sqlite_too_old" and r.params == {"reason": "fts5 secure-delete"}
