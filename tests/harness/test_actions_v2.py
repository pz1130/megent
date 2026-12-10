# tests/harness/test_actions_v2.py
import hashlib
import pytest
from megent.harness.actions import ActionLedger, content_sha256

SEND = {"account": "n163", "from": "alex@example.com", "to": ["B@x.com", "a@x.com", "a@x.com"], "cc": [],
        "subject": "报价", "body": "您好", "in_reply_to": None, "references": [], "message_id": "m1@163.com",
        "attachments": [{"name": "b.pdf", "sha256": "2" * 64, "size": 2}, {"name": "a.pdf", "sha256": "1" * 64, "size": 1}]}


def test_content_hash_is_canonical():
    reordered = {**SEND, "to": ["a@x.com", "b@x.com"], "attachments": list(reversed(SEND["attachments"]))}
    assert content_sha256("mail_send", SEND) == content_sha256("mail_send", reordered)
    assert content_sha256("mail_send", SEND) != content_sha256("mail_send", {**SEND, "body": "您好！"})
    assert content_sha256("mail_send", SEND) != content_sha256(
        "mail_send", {**SEND, "attachments": [{**SEND["attachments"][0], "sha256": "3" * 64}, SEND["attachments"][1]]})


def test_old_rows_survive_migration(conn):
    cols = [r[1] for r in conn.execute("PRAGMA table_info(actions)")]
    assert {"plan_step", "channel", "content", "content_sha256", "card_id", "sent_at"} <= set(cols)


def test_outbound_lifecycle(conn):
    led = ActionLedger(conn)
    aid = led.prepare_outbound("t1", 1, "mail_send", "n163", {"to": SEND["to"], "subject": "报价"}, SEND, 2, "smtp")
    again = led.prepare_outbound("t1", 1, "mail_send", "n163", {"to": SEND["to"], "subject": "报价"}, SEND, 2, "smtp")
    assert again == aid                                          # 同一任务、同样内容：同一个动作
    a = led.get(aid)
    assert a["status"] == "prepared" and a["plan_step"] == 2 and a["channel"] == "smtp"
    assert led.content_of(aid)["body"] == "您好"
    assert led.mark_approved(aid, "c_1") and led.get(aid)["card_id"] == "c_1"
    assert led.mark_sent(aid) and led.get(aid)["sent_at"] is not None
    assert not led.mark_sent(aid)                                # 只有一个赢家
    assert led.mark_ok(aid, "250 OK")
    rows = led.outbound_since("2000-01-01T00:00:00Z")
    assert [r["id"] for r in rows] == [aid] and rows[0]["status"] == "ok"


def test_void_self_done_and_back_to_prepared(conn):
    led = ActionLedger(conn)
    a = led.prepare_outbound("t1", 1, "mail_send", "n163", {}, {**SEND, "body": "1"}, 1, "smtp")
    b = led.prepare_outbound("t1", 1, "mail_send", "n163", {}, {**SEND, "body": "2"}, 1, "smtp")
    c = led.prepare_outbound("t1", 1, "mail_send", "n163", {}, {**SEND, "body": "3"}, 1, "smtp")
    assert led.mark_void(a, "declined") and led.get(a)["receipt"] == "declined"
    assert not led.mark_sent(a)                                  # 作废的不能再发
    assert led.mark_approved(b, "c_2") and led.mark_self_done(b, '{"seq": 7}')
    assert led.mark_approved(c, "c_3") and led.back_to_prepared(c) and led.get(c)["status"] == "prepared"
    assert [x["id"] for x in led.unsettled("t1", kinds=("mail_send",))] == [c]


def test_same_business_content_is_one_action_and_keeps_message_id(conn):
    from megent.harness.actions import business_sha256
    led = ActionLedger(conn)
    a = led.prepare_outbound("t1", 1, "mail_send", "n163", {}, SEND, 1, "smtp")
    again = {**SEND, "message_id": "another@163.com"}                # 重新生成了编号：业务内容一样
    assert business_sha256("mail_send", SEND) == business_sha256("mail_send", again)
    assert led.find_business("t1", "mail_send", business_sha256("mail_send", again))["id"] == a
    assert led.content_of(a)["message_id"] == "m1@163.com"           # 编号只在第一次生成


def test_reopen_void_and_cross_task_sent_lookup(conn):
    from megent.harness.actions import business_sha256
    led = ActionLedger(conn)
    a = led.prepare_outbound("t1", 1, "mail_send", "n163", {}, SEND, 1, "smtp")
    led.mark_void(a, "declined")
    assert led.reopen(a) and led.get(a)["status"] == "prepared" and led.get(a)["attempt"] == 1
    led.mark_approved(a, "c_1"); led.mark_sent(a); led.mark_ok(a, "250")
    hit = led.sent_business_since("mail_send", business_sha256("mail_send", SEND), "2000-01-01T00:00:00Z")
    assert hit["id"] == a


def test_payload_roundtrip_and_tamper(home):
    from megent.harness.actions import content_sha256
    from megent.harness.payloads import PayloadMissing, Payloads
    p = Payloads(home)
    content = {**SEND, "attachments": [{"name": "a.pdf", "sha256": hashlib.sha256(b"x").hexdigest(), "size": 1}]}
    p.write(7, content, {"a.pdf": b"x"})
    assert p.read(7)["body"] == "您好" and p.sha256("mail_send", 7) == content_sha256("mail_send", content)
    (home.outbound_dir / "7" / "a.pdf").write_bytes(b"y")             # 附件被换了
    assert p.sha256("mail_send", 7) != content_sha256("mail_send", content)
    p.drop(7)
    with pytest.raises(PayloadMissing):
        p.sha256("mail_send", 7)


def test_payload_stage_promote_and_sweep(home, conn):
    from megent.harness.payloads import Payloads
    p = Payloads(home)
    staged = p.stage(SEND, {"a.pdf": b"x"})
    led = ActionLedger(conn)
    live = led.prepare_outbound("t1", 1, "mail_send", "n163", {}, SEND, 1, "smtp")
    p.promote(staged, live)
    assert not staged.exists() and p.read(live)["body"] == "您好"
    gone = led.prepare_outbound("t1", 2, "mail_send", "n163", {}, {**SEND, "body": "另一封"}, 1, "smtp")
    p.write(gone, SEND)
    led.mark_void(gone, "task_stopped")
    p.write(99999, SEND)                                              # 库里没有这个动作
    assert p.sweep(conn) == 2
    assert (home.outbound_dir / str(live)).exists() and not (home.outbound_dir / str(gone)).exists()
    p.discard(p.stage(SEND))
    assert list((home.outbound_dir / ".staging").iterdir()) == []


def test_payload_sha256_covers_file_write_bytes(home):
    from megent.harness.actions import content_sha256
    from megent.harness.payloads import Payloads
    p = Payloads(home)
    content = {"items": [{"from": "a.md", "to": "/x/a.md", "root": "/x", "rel": "a.md", "size": 2,
                          "sha256": hashlib.sha256(b"hi").hexdigest(), "before_sha256": None}]}
    p.write(9, content, {"0": b"hi"})
    assert p.sha256("file_write", 9) == content_sha256("file_write", content)
    (home.outbound_dir / "9" / "0").write_bytes(b"ho")                 # 出卡后待写的内容被换了
    assert p.sha256("file_write", 9) != content_sha256("file_write", content)


def test_non_mail_kinds_get_a_new_action_each_call(conn):
    led = ActionLedger(conn)
    a = led.prepare_outbound("t1", 1, "file_write", "", {}, {"items": []}, 1, "local", record_id=10)
    b = led.prepare_outbound("t1", 1, "file_write", "", {}, {"items": []}, 1, "local", record_id=11)
    assert a != b
    m1 = led.prepare_outbound("t1", 1, "mail_send", "n163", {}, SEND, 1, "smtp")
    m2 = led.prepare_outbound("t1", 1, "mail_send", "n163", {}, SEND, 1, "smtp")
    assert m1 == m2


def test_stage2_verify_ignores_new_kinds(conn):
    led = ActionLedger(conn)
    a = led.prepare_outbound("t1", 1, "mail_send", "n163", {}, SEND, 1, "smtp")
    assert led.unsettled("t1") == []                                  # 阶段 2 的恢复核查不碰等审批的发信
    assert [x["id"] for x in led.unsettled("t1", kinds=("mail_send",))] == [a]


def test_secrets_never_stored_in_content(conn):
    led = ActionLedger(conn)
    aid = led.prepare_outbound("t1", 1, "mail_send", "n163", {}, {**SEND, "body": "key sk-ant-api03-" + "A" * 40},
                               1, "smtp")
    assert "sk-ant-api03" not in conn.execute("SELECT content FROM actions WHERE id=?", (aid,)).fetchone()[0]
