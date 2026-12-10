# tests/harness/test_approvals.py
import json
import shutil
import pytest
from megent.db import transaction
from megent.harness.actions import ActionLedger
from megent.harness.approvals import ApprovalStore

SEND = {"account": "n163", "from": "alex@example.com", "to": ["a@x.com"], "cc": [], "subject": "报价",
        "body": "您好", "in_reply_to": None, "references": [], "message_id": "m1@163.com", "attachments": []}


@pytest.fixture
def env(conn, settings, home):
    from megent.harness.payloads import Payloads
    clock = {"t": 1_800_000_000.0}
    led = ActionLedger(conn)
    payloads = Payloads(home)
    store = ApprovalStore(conn, settings, led, payloads, clock=lambda: clock["t"])
    aid = led.prepare_outbound("t1", 1, "mail_send", "n163", {}, SEND, 1, "smtp")
    payloads.write(aid, SEND)
    with transaction(conn):
        apid = store.open_in_txn(aid, "c_1")
    store.home = home
    return store, led, aid, apid, clock


def test_approve_then_check_ok(env):
    store, led, aid, apid, clock = env
    with transaction(store.conn):
        assert store.approve_in_txn("c_1", "client") == apid
    assert store.check(apid) is None and led.get(aid)["status"] == "approved"


def test_content_change_breaks_binding(env, conn):
    store, led, aid, apid, clock = env
    with transaction(conn):
        store.approve_in_txn("c_1", "client")
    f = store.home.outbound_dir / str(aid) / "payload.json"
    f.write_text(json.dumps({**SEND, "body": "被改过的正文"}, ensure_ascii=False))   # 真正要发的东西被动过
    assert store.check(apid) == "changed"
    with transaction(conn):
        assert store.claim_in_txn(apid) == "changed"
    assert led.get(aid)["status"] == "approved"                    # 没领到，没记成已发出


def test_db_hash_field_alone_cannot_pass(env, conn):
    store, led, aid, apid, clock = env
    with transaction(conn):
        store.approve_in_txn("c_1", "client")
    f = store.home.outbound_dir / str(aid) / "payload.json"
    f.write_text(json.dumps({**SEND, "to": ["evil@x.com"]}))
    conn.execute("UPDATE actions SET content_sha256=(SELECT content_sha256 FROM actions WHERE id=?) WHERE id=?", (aid, aid))
    assert store.check(apid) == "changed"                           # 只看文件现算的，不信库里的字段


def test_missing_payload_is_changed(env, conn):
    store, led, aid, apid, clock = env
    with transaction(conn):
        store.approve_in_txn("c_1", "client")
    shutil.rmtree(store.home.outbound_dir / str(aid))
    assert store.check(apid) == "changed"


def test_epoch_bump_voids(env, conn):
    store, led, aid, apid, clock = env
    with transaction(conn):
        store.approve_in_txn("c_1", "client")
        store.bump_epoch_in_txn()
    assert store.check(apid) == "settings"


def test_expiry_after_24h(env, conn):
    store, led, aid, apid, clock = env
    with transaction(conn):
        store.approve_in_txn("c_1", "feishu")
    clock["t"] += 86400 - 1
    assert store.check(apid) is None and store.expired() == []
    clock["t"] += 2
    assert store.check(apid) == "expired" and store.expired() == [apid]


def test_pending_cannot_be_claimed_and_claimed_only_once(env, conn):
    store, led, aid, apid, clock = env
    assert store.check(apid) == "pending"
    with transaction(conn):
        assert store.claim_in_txn(apid) == "pending"
        store.approve_in_txn("c_1", "client")
        assert store.claim_in_txn(apid) is None
        assert store.claim_in_txn(apid) == "used"
    assert led.get(aid)["status"] == "sent"


def test_epoch_bumped_after_check_still_blocks_claim(env, conn):
    """检查过了、在等邮箱同步时你收回了放手（epoch 加一）：领取那一刻再查，领不到。"""
    store, led, aid, apid, clock = env
    with transaction(conn):
        store.approve_in_txn("c_1", "client")
    assert store.check(apid) is None
    with transaction(conn):
        store.bump_epoch_in_txn()
    with transaction(conn):
        assert store.claim_in_txn(apid) == "settings"
    assert led.get(aid)["status"] == "approved"


def test_new_card_for_same_action_supersedes(env, conn):
    store, led, aid, apid, clock = env
    with transaction(conn):
        second = store.open_in_txn(aid, "c_2")
    assert store.for_card("c_1")["status"] == "void" and store.for_card("c_1")["void_reason"] == "superseded"
    assert store.for_card("c_2")["id"] == second


def test_task_stop_voids_open_approvals(env, conn):
    store, led, aid, apid, clock = env
    with transaction(conn):
        cards = store.void_for_task_in_txn("t1", "task_stopped")
    assert cards == ["c_1"] and store.check(apid) == "task_stopped"
    assert led.get(aid)["status"] == "void"


def test_stop_all_voids_open_approvals_of_kind(env, conn):
    store, led, aid, apid, clock = env
    conn.execute("UPDATE tasks SET state='done' WHERE id='t1'")            # 任务已交付，审批还开着
    with transaction(conn):
        cards = store.void_open_of_kind_in_txn("mail_send", "task_stopped")
        assert store.void_open_of_kind_in_txn("connector_call", "task_stopped") == []
    assert cards == ["c_1"] and led.get(aid)["status"] == "void"


def test_claim_held_while_paused_all(env, conn, settings):
    store, led, aid, apid, clock = env
    with transaction(conn):
        store.approve_in_txn("c_1", "client")
    settings.set("system.paused_all", {"by": "user", "reason": "pause_all", "at": "x"})
    with transaction(conn):
        assert store.claim_in_txn(apid) == "paused"
    assert store.for_card("c_1")["status"] == "approved" and led.get(aid)["status"] == "approved"
    settings.set("system.paused_all", None)
    with transaction(conn):
        assert store.claim_in_txn(apid) is None
    assert led.get(aid)["status"] == "sent"


def test_void_open_actions_in_txn_is_pure_sql(env, conn):
    from megent.harness.approvals import void_open_actions_in_txn
    store, led, aid, apid, clock = env
    conn.execute("INSERT INTO cards (id, task_id, kind, prompt, options, data, status, created_at) "
                 "VALUES ('c_1', 't1', 'mail_send', '{}', '[]', '{}', 'open', 'x')")
    with transaction(conn):
        cards, n = void_open_actions_in_txn(conn, None)
    assert cards == ["c_1"] and n == 1 and led.get(aid)["status"] == "void"
    assert conn.execute("SELECT status FROM cards WHERE id='c_1'").fetchone()[0] == "void"


def test_decline_and_edit_void_the_action(env, conn):
    store, led, aid, apid, clock = env
    with transaction(conn):
        store.decide_in_txn("c_1", "edit", "client")
    assert store.for_card("c_1")["status"] == "edit" and led.get(aid)["status"] == "void"
    assert led.get(aid)["receipt"] == "edit"


def test_unuse_only_from_used(env, conn):
    store, led, aid, apid, clock = env
    with transaction(conn):
        store.approve_in_txn("c_1", "client")
        assert store.claim_in_txn(apid) is None
    assert led.get(aid)["status"] == "sent"
    with transaction(conn):
        assert store.unuse_in_txn(apid) is True
    assert store.for_id(apid)["status"] == "approved" and led.get(aid)["status"] == "approved"
    with transaction(conn):
        assert store.unuse_in_txn(apid) is False
