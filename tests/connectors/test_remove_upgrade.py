# tests/connectors/test_remove_upgrade.py
import pytest
from megent.connectors.registry import Registry, RegistryEntry
from tests.connectors.test_install import fetch, inst  # noqa: F401
from tests.control.conftest import api3, harness2, harness2_habits, harness2_inbox, stack  # noqa: F401
from tests.fakes import FakeKeychain


async def test_remove_deletes_dir_tokens_and_cards(inst, home, conn, settings):
    installer, store, calls, bin_dir = inst
    kc = FakeKeychain({"connector:k_x:NOTION_TOKEN": "tok", "mail:n163": "pw"})
    installer._keychain = kc
    entry = await Registry(fetch).get("com.foreverworks/notion")
    row = await installer.install(entry, "personal", "t1", 2, "x")
    kc.data[f"connector:{row['id']}:NOTION_TOKEN"] = "tok"
    before = settings.get("approval.epoch")
    await installer.remove(row["id"])
    assert store.get(row["id"])["status"] == "removed" and not (home.connectors_dir / row["id"]).exists()
    assert f"connector:{row['id']}:NOTION_TOKEN" not in kc.data and kc.data["mail:n163"] == "pw"
    assert settings.get("approval.epoch") == before + 1
    assert store.by_name("com.foreverworks/notion", "personal") is None


async def test_upgrade_keeps_old_until_new_installs(inst, home):
    installer, store, calls, bin_dir = inst
    entry = await Registry(fetch).get("com.foreverworks/notion")
    row = await installer.install(entry, "personal", "t1", 2, "x")
    newer = RegistryEntry(**{**entry.__dict__, "version": "0.2.0"})

    async def bad(argv, cwd, env, timeout):
        return 1, "404"

    good = installer._run_cmd
    installer._run_cmd = bad
    with pytest.raises(Exception):
        await installer.upgrade(newer, "personal", "t2", 1, "新版本修了 bug")
    assert store.get(row["id"])["version"] == "0.1.0" and (home.connectors_dir / row["id"]).exists()
    installer._run_cmd = good
    up = await installer.upgrade(newer, "personal", "t2", 1, "新版本修了 bug")
    assert up["id"] == row["id"] and up["version"] == "0.2.0" and up["status"] == "installed"


async def test_same_name_in_two_drawers(inst, home):
    installer, store, calls, bin_dir = inst
    entry = await Registry(fetch).get("com.foreverworks/notion")
    a = await installer.install(entry, "personal", "t1", 1, "x")
    b = await installer.install(entry, "work", "t2", 1, "y")
    assert a["id"] != b["id"] and store.by_name(entry.name, "work")["id"] == b["id"]
    await installer.remove(a["id"])
    assert store.by_name(entry.name, "work")["status"] == "installed"


async def test_remove_command(api3):
    h = api3
    routed = h.commands.classify("卸掉 notion")
    assert routed is not None and routed.kind == "connector_remove" and routed.groups["name"].strip() == "notion"
