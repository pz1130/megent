# tests/control/test_client_api_v6.py
import hashlib
import json

import pytest

from megent.cards import CardOption
from megent.control.client_api import API_VERSION, CLIENT_METHODS
from megent.rpc.protocol import RpcError


def test_api_version():
    assert API_VERSION == 14
    assert {
        "action.detail",
        "ledger.list",
        "writeback.undo",
        "letgo.list",
        "letgo.revoke",
        "connectors.list",
        "connectors.set_secret",
        "connectors.set_tier",
        "connectors.remove",
        "weekly.last",
        "weekly.undo",
    } <= CLIENT_METHODS


async def test_card_answer_with_text(api5):
    h = api5
    cid = await h.cards.create(
        None,
        "weekly",
        {"text": "x", "examples": ["e1", "e2"]},
        [CardOption("accept", label="认可")],
        data={"free_text": True, "drawer": "personal"},
    )
    seen = []
    h.cards.on_answer("weekly", lambda card, opt: seen.append(card.answer) or [])
    view = [c for c in (await h.call("home.get"))["needs_you"] if c.get("card_id") == cid] or [h.cards.client_view(cid)]
    assert view[0]["free_text"] is True
    assert view[0]["action_id"] is None
    assert view[0]["examples"] == ["e1", "e2"]
    with pytest.raises(RpcError):
        await h.call("card.answer", {"card_id": cid, "option_id": "__text__"})
    r = await h.call("card.answer", {"card_id": cid, "option_id": "__text__", "text": "改成这句"})
    assert r["accepted"] and seen == ["改成这句"]


async def test_client_view_exposes_action_id_and_null_examples(api5):
    h = api5
    t = await h.submit("发邮件")
    cid = await h.cards.create(
        t.id,
        "mail_send",
        {"text": "发邮件？"},
        [CardOption("approve", label="发")],
        data={"drawer": "work", "action_id": 42},
    )
    view = h.cards.client_view(cid)
    assert view["free_text"] is False
    assert view["action_id"] == 42
    assert view["examples"] is None


async def test_connector_secret_goes_to_keychain_only(api5, conn):
    h = api5
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, env, argv,"
        " created_at) VALUES ('k_00000001', 'x/n', 'n', 'npm', 'p', '1', 'personal', 'installed',"
        " '[{\"name\": \"TOKEN\", \"description\": \"t\", \"required\": true, \"secret\": true}]', '[]', 'x')"
    )
    r = await h.call("connectors.set_secret", {"id": "k_00000001", "name": "TOKEN", "value": "secret-value-123"})
    assert r["ok"] and h.keychain.data["connector:k_00000001:TOKEN"] == "secret-value-123"
    dump = "\n".join(str(row) for row in conn.execute("SELECT * FROM connectors"))
    assert "secret-value-123" not in dump
    items = (await h.call("connectors.list"))["items"]
    assert items[0]["secrets"] == [{"name": "TOKEN", "description": "t", "required": True, "filled": True}]
    with pytest.raises(RpcError):
        await h.call("connectors.set_secret", {"id": "k_00000001", "name": "OTHER", "value": "x"})
    assert "connector:k_00000001:TOKEN" in h.api.settings.secret_names()  # 重启后 known.refresh 还能装回来
    assert "secret-value-123" in h.api.known.values()


async def test_connector_secret_keychain_locked_not_filled(api5, conn):
    h = api5
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, env, argv,"
        " created_at) VALUES ('k_00000003', 'x/q', 'q', 'npm', 'p', '1', 'personal', 'installed',"
        " '[{\"name\": \"TOKEN\", \"description\": \"t\", \"required\": true, \"secret\": true}]', '[]', 'x')"
    )
    h.api.keychain.locked = True  # FakeKeychain：锁着时抛 KeychainLocked
    with pytest.raises(RpcError, match="locked"):
        await h.call("connectors.set_secret", {"id": "k_00000003", "name": "TOKEN", "value": "v-123456"})
    items = {i["id"]: i for i in (await h.call("connectors.list"))["items"]}
    assert items["k_00000003"]["secrets"][0]["filled"] is False


async def test_set_tier_floor_and_remove(api5, conn):
    h = api5
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, argv, created_at)"
        " VALUES ('k_00000002', 'x/m', 'm', 'npm', 'p', '1', 'personal', 'authorized', '[]', 'x')"
    )
    conn.execute("INSERT INTO connector_functions (connector_id, name, description, input_schema, hints, suggested_tier, tier) VALUES ('k_00000002', 'delete_page', 'Delete', '{}', '{}', 3, 3)")
    conn.execute("INSERT INTO connector_functions (connector_id, name, description, input_schema, hints, suggested_tier, tier) VALUES ('k_00000002', 'search_pages', 'Search', '{}', '{}', 1, 1)")
    with pytest.raises(RpcError):
        await h.call("connectors.set_tier", {"id": "k_00000002", "function": "delete_page", "tier": 2})
    r = await h.call("connectors.set_tier", {"id": "k_00000002", "function": "search_pages", "tier": 2})
    assert r == {"ok": True}
    items = (await h.call("connectors.list"))["items"]
    fns = {f["name"]: f for f in items[0]["functions"]}
    assert fns["delete_page"]["floor"] == 3
    assert fns["search_pages"]["tier"] == 2

    rem = await h.call("connectors.remove", {"id": "k_00000002"})
    assert rem == {"ok": True}
    assert (await h.call("connectors.list"))["items"] == []
    assert (await h.call("connectors.remove", {"id": "k_00000002"})) == {"ok": False}


async def test_ledger_action_detail_and_letgo_endpoints(api5, conn):
    h = api5
    assert (await h.call("ledger.list"))["items"] == []
    assert (await h.call("letgo.list"))["items"] == []
    assert (await h.call("letgo.revoke", {"id": "lg_00000000"}))["ok"] is False

    t = await h.submit("发日报")
    aid = h.ledger.prepare_outbound(
        t.id, 1, "mail_send", "qq", {"to": ["a@x.com"]},
        {"account": "qq", "to": ["a@x.com"], "subject": "日报", "body": "正文"},
        1, "client",
    )
    h.payloads.write(aid, {"account": "qq", "to": ["a@x.com"], "subject": "日报", "body": "正文"})
    cid = await h.cards.create(t.id, "mail_send", {"text": "发？"}, [CardOption("approve", label="发")])
    h.approvals.open_in_txn(aid, cid)
    h.approvals.approve_in_txn(cid, "client")
    h.ledger.mark_sent(aid)
    h.ledger.mark_ok(aid, json.dumps({"msg_id": "m1"}))

    listed = (await h.call("ledger.list"))["items"]
    assert len(listed) == 1 and listed[0]["id"] == aid
    detail = await h.call("action.detail", {"action_id": aid})
    assert detail["id"] == aid and detail["card_id"] == cid and detail["content"]["subject"] == "日报"

    conn.execute(
        "INSERT INTO letgo (id, drawer, task_type, audience, purpose, language, status, samples, decided_at, created_at)"
        " VALUES ('lg_11111111', 'personal', 'email', '供应商', 'request', 'en', 'active', '[]', '2026-11-20T00:00:00.000Z', '2026-11-20T00:00:00.000Z'),"
        "        ('lg_22222222', 'personal', 'email', '家人', 'chat', 'zh', 'proposed', '[]', NULL, '2026-11-20T00:00:00.000Z')"
    )
    lg_items = (await h.call("letgo.list"))["items"]
    assert [i["id"] for i in lg_items] == ["lg_11111111"]
    assert lg_items[0]["scene"]
    assert (await h.call("letgo.revoke", {"id": "lg_11111111"})) == {"ok": True}
    assert (await h.call("letgo.list"))["items"] == []


async def test_writeback_undo_endpoint(api5, tmp_path):
    h = api5
    root = tmp_path / "docs"
    root.mkdir()
    target = root / "note.txt"
    before_bytes = b"old"
    after_bytes = b"new"
    target.write_bytes(after_bytes)
    t = await h.submit("改文件")
    snap_dir = h.intake.paths.file_snapshots_root / "writeback"
    aid = h.ledger.prepare_outbound(
        t.id, 1, "file_write", "local", {"paths": [str(target)]},
        {"items": [{
            "root": str(root),
            "rel": "note.txt",
            "to": str(target),
            "sha256": hashlib.sha256(after_bytes).hexdigest(),
            "before_sha256": hashlib.sha256(before_bytes).hexdigest(),
        }]},
        1, "client", record_id=1,
    )
    h.ledger.mark_approved(aid, "c_wb1")
    h.ledger.mark_sent(aid)
    h.ledger.mark_ok(aid, json.dumps({"written": [str(target)]}))
    (snap_dir / str(aid)).mkdir(parents=True, exist_ok=True)
    (snap_dir / str(aid) / "0").write_bytes(before_bytes)

    res = await h.call("writeback.undo", {"action_id": aid})
    assert res == {"restored": [str(target)], "skipped": []}
    assert target.read_bytes() == before_bytes

    t2 = await h.submit("另一个")
    aid2 = h.ledger.prepare_outbound(
        t2.id, 1, "file_write", "local", {}, {"items": []}, 1, "client", record_id=2,
    )
    with pytest.raises(RpcError):
        await h.call("writeback.undo", {"action_id": aid2})


async def test_weekly_last_and_undo(api5, conn, memory, draft_of):
    h = api5

    res = memory.create("w1", draft_of("旧内容", drawer="work"))
    rid = res.record_id
    memory.update("w2", rid, expected_version=1, changes={"content": "新内容"}, reason="tidy")
    cur = conn.execute(
        "INSERT INTO weekly_runs (drawer, week, status, tidy_done, reflect_done, counts, since_at, until_at, started_at, finished_at)"
        " VALUES ('work', '2026-W47', 'done', 1, 1, '{\"updated\":1,\"merged\":0,\"notes\":0,\"refs\":0}',"
        "         '2026-11-16T00:00:00Z', '2026-11-22T20:00:00Z', '2026-11-22T20:00:00Z', '2026-11-22T20:01:00Z')"
    )
    run_id = cur.lastrowid
    cid = h.tidy_changes.record_in_txn(
        run_id, "memory_update", rid,
        {"record_id": rid, "version": 1, "status": "active", "content": "旧内容"},
        {"record_id": rid, "version": 2, "status": "active", "content": "新内容"},
    )
    wcid = await h.cards.create(
        None, "weekly", {"text": "建议改一下", "examples": ["对话1"]},
        [CardOption("accept", label="认可")],
        data={"drawer": "work", "free_text": True, "examples": ["对话1"]},
    )

    last = await h.call("weekly.last", {"drawer": "work"})
    assert len(last["runs"]) == 1 and last["runs"][0]["week"] == "2026-W47"
    assert len(last["changes"]) == 1 and last["changes"][0]["id"] == cid and last["changes"][0]["undone"] is False
    assert [c["card_id"] for c in last["cards"]] == [wcid]

    u1 = await h.call("weekly.undo", {"change_id": cid})
    assert u1 == {"result": "undone"}
    u2 = await h.call("weekly.undo", {"change_id": cid})
    assert u2 == {"result": "already"}


async def test_mail_account_change_bumps_epoch(api5):
    h = api5
    before = h.settings.get("approval.epoch")
    await h.call("settings.set", {"key": "mail.accounts", "value": []})
    assert h.settings.get("approval.epoch") == before + 1
