# tests/control/test_ledger_view.py
from datetime import datetime
from megent.control.ledger_view import LedgerView
from megent.db import transaction
from megent.harness.actions import ActionLedger
from megent.harness.approvals import ApprovalStore
from megent.harness.payloads import Payloads
from megent.outbox import render_text

SEND = {
    "account": "n163",
    "from": "alex@example.com",
    "to": ["a@x.com"],
    "cc": [],
    "subject": "报价",
    "body": "您好",
    "in_reply_to": None,
    "references": [],
    "message_id": "m1@163.com",
    "attachments": [],
}


def test_week_lists_done_outbound_only(conn, tasks, history):
    t = tasks.create(history.new_session("x"), "回信", "client")
    led = ActionLedger(conn)
    ok = led.prepare_outbound(t.id, 1, "mail_send", "n163", {}, SEND, 1, "smtp")
    led.mark_approved(ok, "c_1")
    led.mark_sent(ok)
    led.mark_ok(ok, "250")
    led.prepare_outbound(t.id, 1, "mail_send", "n163", {}, {**SEND, "body": "2"}, 1, "smtp")
    led.prepare(t.id, 1, "mail_save_draft", "n163", {"subject": "x"}, "draft:1")
    now = datetime.now().timestamp()
    view = LedgerView(conn, led, clock=lambda: now)
    rows = view.list("2000-01-01T00:00:00Z", None)
    assert [r["id"] for r in rows] == [ok] and rows[0]["summary"] == "发信《报价》给 a@x.com"
    text = render_text({"parts": view.week_parts()})
    assert "这周" in text and "发信《报价》给 a@x.com（成功）" in text


def test_detail_has_content_and_card(conn, tasks, history, settings, home):
    t = tasks.create(history.new_session("x"), "回信", "client")
    led = ActionLedger(conn)
    store = ApprovalStore(conn, settings, led, Payloads(home))
    aid = led.prepare_outbound(t.id, 1, "mail_send", "n163", {}, SEND, 1, "smtp")
    Payloads(home).write(aid, SEND)
    with transaction(conn):
        store.open_in_txn(aid, "c_9")
        store.approve_in_txn("c_9", "feishu")
    d = LedgerView(conn, led).detail(aid)
    assert d["content"]["body"] == "您好" and d["approvals"][0]["card_id"] == "c_9"
    assert d["approvals"][0]["decided_via"] == "feishu"


def test_empty_week(conn):
    text = render_text({"parts": LedgerView(conn, ActionLedger(conn)).week_parts()})
    assert text == "这周没有替你发过、删过什么。"


async def test_command_routes(api3):
    h = api3
    assert h.commands.classify("这周你替我发了什么") is None
    h.commands.ledger_view = LedgerView(h.conn, ActionLedger(h.conn))
    routed = h.commands.classify("这周你替我发了什么")
    assert routed is not None and routed.kind == "ledger_week"
