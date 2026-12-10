# tests/control/test_client_api_v8_skills.py
import pytest

from megent.control.client_api import CLIENT_METHODS
from megent.rpc.protocol import RpcError
from tests.skills.test_pack import make_pack
from tests.skills.test_export_gather import env  # noqa: F401

BODY = "---\nname: ppt-maker\ndescription: 做 PPT\n---\n# 步骤\n"


def test_methods():
    assert {"skills.list", "skills.get", "skills.set_enabled", "skills.delete", "skills.import_path", "skills.import_url",
            "skills.import_fetch", "skills.import_report", "skills.import_confirm", "skills.import_cancel",
            "skills.export_start", "skills.draft_get", "skills.draft_save", "skills.draft_generate", "skills.draft_discard",
            "skills.export_install", "skills.export_delete"} <= CLIENT_METHODS


async def test_import_list_toggle_get_delete(api8, tmp_path):
    h = api8
    d = make_pack(tmp_path, "ppt-maker", BODY)
    iid = (await h.call("skills.import_path", {"path": str(d)}))["id"]
    rep = await h.call("skills.import_report", {"id": iid, "drawer": "work"})
    assert rep["packs"][0]["name"] == "ppt-maker"
    [sid] = (await h.call("skills.import_confirm", {"id": iid, "drawer": "work", "picks": [0]}))["ids"]
    items = (await h.call("skills.list"))["items"]
    assert items[0]["id"] == sid and items[0]["origin"] == "file" and items[0]["enabled"]
    got = await h.call("skills.get", {"id": sid})
    assert got["files"]["SKILL.md"].startswith("---") and got["uses"] == []
    await h.call("skills.set_enabled", {"id": sid, "enabled": False})
    assert (await h.call("skills.list"))["items"][0]["enabled"] is False
    await h.call("skills.delete", {"id": sid})
    assert (await h.call("skills.list"))["items"] == []


async def test_bad_url_is_invalid_params(api8):
    with pytest.raises(RpcError):
        await api8.call("skills.import_url", {"url": "http://example.com/x.zip"})


async def test_export_refusals_are_readable(api8):
    h = api8
    t = await h.submit("做 PPT")
    with pytest.raises(RpcError) as e:
        await h.call("skills.export_start", {"task_id": t.id})
    assert "还没做完" in str(e.value)


@pytest.fixture(autouse=True)
def in_process_rpc(monkeypatch):
    from megent.rpc.server import RpcServer
    async def start(server):
        pass
    monkeypatch.setattr(RpcServer, "start", start)


async def test_export_review_generate_install_delete(api8, env, tmp_path):
    from tests.skills.test_export_finish import ready_draft
    exporter, _, _, _, _ = env
    api8.api.skill_exporter = exporter
    did, _ = await ready_draft(env)
    draft = await api8.call("skills.draft_get", {"id": did})
    await api8.call("skills.draft_save", {"id": did, "files": {"SKILL.md": draft["files"]["SKILL.md"] + "\n王建国"}})
    args = {"id": did, "dest_dir": str(tmp_path), "confirmed": False}
    assert not (await api8.call("skills.draft_generate", args))["written"]
    assert (await api8.call("skills.draft_generate", {**args, "confirmed": True}))["written"]
    row, = (await api8.call("skills.list"))["exports"]
    assert row["draft_id"] == did and row["can_open"]
    installed = await api8.call("skills.export_install", {"id": row["id"], "drawer": "work"})
    assert (await api8.call("skills.get", {"id": installed["skill_id"]}))["skill"]["origin"] == "export"
    await api8.call("skills.export_delete", {"id": row["id"]})
    listing = await api8.call("skills.list")
    assert not listing["drafts"] and not listing["exports"] and listing["items"]


async def test_untrusted_ids_and_preview_limit(api8, tmp_path, monkeypatch):
    import megent.control.api_skills as routes
    for method in ["skills.draft_discard", "skills.import_cancel", "skills.delete"]:
        with pytest.raises(RpcError):
            await api8.call(method, {"id": "../outside"})
    monkeypatch.setattr(routes, "SKILL_VIEW_MAX_BYTES", 5)
    root = tmp_path / "preview"
    root.mkdir()
    (root / "a").write_bytes(b"\x00")
    (root / "b").write_text("text")
    (root / "c").write_text("oversized")
    (root / "d").symlink_to(tmp_path / "private")
    views, truncated = routes.preview_files(root)
    assert truncated and views == {"a": None, "b": "text", "c": None, "d": None}


async def test_import_shared_then_move_between_drawers(api8, tmp_path):
    h = api8
    d = make_pack(tmp_path, "ppt-maker", BODY)
    iid = (await h.call("skills.import_path", {"path": str(d)}))["id"]
    await h.call("skills.import_report", {"id": iid, "drawer": "both"})
    [sid] = (await h.call("skills.import_confirm", {"id": iid, "drawer": "both", "picks": [0]}))["ids"]
    item = next(i for i in (await h.call("skills.list"))["items"] if i["id"] == sid)
    assert item["drawer"] == "both"
    await h.call("skills.set_drawer", {"id": sid, "drawer": "personal"})
    assert next(i for i in (await h.call("skills.list"))["items"] if i["id"] == sid)["drawer"] == "personal"
    with pytest.raises(RpcError):
        await h.call("skills.set_drawer", {"id": sid, "drawer": "bank"})


async def test_move_refuses_name_clash_and_presets(api8, conn, home, tmp_path):
    from megent.db import transaction
    from megent.skills.pack import find_packs
    from megent.skills.presets import sync_presets
    h = api8
    store = h.api.skills
    ids = []
    for drawer in ("work", "both"):
        [info] = find_packs(make_pack(tmp_path / drawer, "ppt-maker", BODY).parent)
        with transaction(conn):
            ids.append(store.add_in_txn(info, drawer=drawer, origin="file", origin_url=None, from_others=True))
    with pytest.raises(RpcError) as e:
        await h.call("skills.set_drawer", {"id": ids[0], "drawer": "both"})
    assert "ppt-maker" in str(e.value) and store.get(ids[0])["drawer"] == "work"
    sync_presets(conn, home, store)
    preset = store.by_name("both", "docx")
    for method, params in (("skills.set_drawer", {"id": preset["id"], "drawer": "work"}),
                           ("skills.delete", {"id": preset["id"]})):
        with pytest.raises(RpcError):
            await h.call(method, params)
    assert store.get(preset["id"])["drawer"] == "both"
