# tests/mail/test_send_executor.py
import asyncio
import json
import pytest
from megent.db import transaction
from megent.harness.approvals import void_open_actions_in_txn
from megent.mail.outbound import SendExecutor
from megent.mail.smtp import SentCopy, SmtpBeforeData
from megent.tasks.store import TaskState as S
from tests.fakes import raw_mail
from tests.mail.conftest import outgoing_texts
from tests.mail.test_prepare_send import args
from tests.mail.test_selfdone import mail


@pytest.fixture
async def ex(outbound):
    env = outbound

    async def no_sleep(s):
        env.clock["t"] += s

    copy = SentCopy(env.conn, env.settings, env.sync, sleep=no_sleep, clock=lambda: env.clock["t"])
    executor = SendExecutor(
        env.conn, env.settings, env.ledger, env.approvals, env.cards, env.notifier,
        env.smtp, copy, env.out._selfdone, env.approvals._payloads, clock=lambda: env.clock["t"],
    )
    executor.register(env.cards)
    await env.out.prepare_send(env.lease, env.cfg, args(env), 7)
    env.card = env.cards.open_cards()[0]
    env.action_id = env.card.data["action_id"]
    env.ex = executor
    return env


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


async def test_approve_sends_once_and_saves_one_sent_copy(ex):
    env = ex
    await env.cards.answer(env.card.id, "approve", "client")
    await settle()
    assert len(env.smtp.sent) == 1
    sender, rcpts, raw = env.smtp.sent[0]
    assert sender == "alex@example.com" and rcpts == ["a@x.com"]
    assert b"In-Reply-To: <orig@x>" in raw and b"Message-ID: <" in raw
    assert env.ledger.get(env.action_id)["status"] == "ok"
    assert len(env.box.appended) == 1 and env.box.appended[0][0] == "已发送"
    assert any("已经发给 a@x.com" in t for t in outgoing_texts(env.conn))


async def test_approve_and_decline_race_sends_at_most_once(ex):
    env = ex
    r1 = await env.cards.answer(env.card.id, "approve", "feishu")
    r2 = await env.cards.answer(env.card.id, "decline", "client")
    await settle()
    assert r1.accepted and not r2.accepted and r2.already_via == "feishu"
    assert len(env.smtp.sent) == 1


async def test_second_run_does_not_send_again(ex):
    env = ex
    await env.cards.answer(env.card.id, "approve", "client")
    await settle()
    assert await env.ex.run(env.action_id) in ("ok", "used")
    assert len(env.smtp.sent) == 1


async def test_self_done_after_approval_cancels(ex):
    env = ex
    env.box.folders["已发送"]["msgs"][9] = mail(
        "mine@163.com", "Re: 报价", "我已经回过了", to="a@x.com",
        in_reply_to="orig@x", date="Sat, 21 Nov 2099 12:00:00 +0800",
    )
    await env.cards.answer(env.card.id, "approve", "client")
    await settle()
    assert env.smtp.sent == [] and env.ledger.get(env.action_id)["status"] == "self_done"
    assert any("你已经自己回了" in t for t in outgoing_texts(env.conn))


async def test_selfdone_unchecked_still_sends_and_notes_it(ex):
    env = ex

    async def broken(account):
        raise OSError("down")

    env.sync.sync_account = broken
    await env.cards.answer(env.card.id, "approve", "client")
    await settle()
    assert len(env.smtp.sent) == 1 and env.ledger.get(env.action_id)["status"] == "ok"
    assert json.loads(env.ledger.get(env.action_id)["receipt"])["selfdone"] == "unchecked"


async def test_connect_failure_retries_until_expiry_then_reasks(ex):
    env = ex
    env.smtp.fail = "connect"
    await env.cards.answer(env.card.id, "approve", "client")
    await settle()
    assert env.ledger.get(env.action_id)["status"] == "approved" and env.smtp.sent == []
    env.clock["t"] += 300
    await env.ex.sweep()
    assert env.smtp.sent == []
    env.clock["t"] += 86400
    await env.ex.sweep()
    assert env.ledger.get(env.action_id)["status"] == "prepared"
    new = [c for c in env.cards.open_cards() if c.kind == "mail_send"]
    assert len(new) == 1 and new[0].id != env.card.id
    assert "24 小时里没发出去" in env.cards.client_view(new[0].id)["prompt"]


async def test_failure_after_data_is_unknown_never_resent(ex):
    env = ex
    env.smtp.fail = "after_data"
    await env.cards.answer(env.card.id, "approve", "client")
    await settle()
    assert env.ledger.get(env.action_id)["status"] == "unknown"
    env.clock["t"] += 3600
    await env.ex.sweep()
    assert len(env.smtp.sent) == 1
    assert any("确认不了" in t and "没有重发" in t for t in outgoing_texts(env.conn))


async def test_unknown_but_found_in_sent_is_ok(ex):
    env = ex
    env.smtp.fail = "after_data"
    env.settings.set("mail.sent_copy", {"n163": "auto"})
    mid = json.loads(env.conn.execute("SELECT content FROM actions").fetchone()[0])["message_id"]
    env.box.folders["已发送"]["msgs"][3] = raw_mail(mid, "Re: 报价", "x", frm="alex@example.com")
    await env.cards.answer(env.card.id, "approve", "client")
    await settle()
    assert env.ledger.get(env.action_id)["status"] == "ok"


async def test_partial_refusal_is_ok_and_reported(ex):
    env = ex
    env.smtp.fail = "partial"
    await env.out.prepare_send(env.lease, env.cfg, args(env, to=["a@x.com", "nobody@x.com"], body="另一封"), 9)
    card = [c for c in env.cards.open_cards() if c.id != env.card.id][0]
    await env.cards.answer(card.id, "approve", "client")
    await settle()
    aid = card.data["action_id"]
    assert env.ledger.get(aid)["status"] == "ok" and len(env.smtp.sent) == 1
    assert json.loads(env.ledger.get(aid)["receipt"])["refused"] == {"nobody@x.com": "550 no such user"}
    assert any("nobody@x.com" in t and "没收到" in t for t in outgoing_texts(env.conn))


async def test_rejected_is_failed(ex):
    env = ex
    env.smtp.fail = "rejected"
    await env.cards.answer(env.card.id, "approve", "client")
    await settle()
    assert env.ledger.get(env.action_id)["status"] == "failed"
    assert any("没发出去" in t for t in outgoing_texts(env.conn))


async def test_settings_tightened_after_approval_voids(ex):
    env = ex
    env.smtp.fail = "connect"
    await env.cards.answer(env.card.id, "approve", "client")
    await settle()
    with transaction(env.conn):
        env.approvals.bump_epoch_in_txn()
    env.smtp.fail = None
    env.clock["t"] += 300
    await env.ex.sweep()
    assert env.smtp.sent == [] and env.ledger.get(env.action_id)["status"] == "void"


async def test_approved_before_crash_is_sent_on_recover(ex):
    env = ex
    with transaction(env.conn):
        env.approvals.approve_in_txn(env.card.id, "client")
    assert env.smtp.sent == []
    assert await env.ex.recover() == 1
    await settle()
    assert len(env.smtp.sent) == 1 and env.ledger.get(env.action_id)["status"] == "ok"


async def test_sent_before_crash_is_never_resent(ex):
    env = ex
    with transaction(env.conn):
        apid = env.approvals.approve_in_txn(env.card.id, "client")
        env.approvals.claim_in_txn(apid)
    await env.ex.recover()
    await settle()
    assert env.smtp.sent == [] and env.ledger.get(env.action_id)["status"] == "unknown"


async def test_sweep_picks_up_lost_start(ex):
    env = ex
    with transaction(env.conn):
        env.approvals.approve_in_txn(env.card.id, "client")
    env.clock["t"] += 61
    await env.ex.sweep()
    await settle()
    assert len(env.smtp.sent) == 1


async def test_task_stopped_voids_card(ex):
    env = ex
    with transaction(env.conn):
        ids = env.ex.on_task_stopped_in_txn(env.t.id)
    assert ids == [env.card.id] and not env.cards.is_open(env.card.id)


async def test_stop_all_covers_delivered_task(ex):
    """任务已经交付、卡还开着；另一封连不上在等重试。"全部停下"两封都要拦住。"""
    env = ex
    env.smtp.fail = "connect"
    await env.out.prepare_send(env.lease, env.cfg, args(env, to=["b@x.com"], body="第二封", reply_to_mail_id=None), 9)
    second = [c for c in env.cards.open_cards() if c.id != env.card.id][0]
    await env.cards.answer(second.id, "approve", "client")
    await settle()
    assert env.ledger.get(second.data["action_id"])["receipt"] == "connect"
    env.tasks.transition(env.t.id, S.DONE, "delivered")
    with transaction(env.conn):
        ids = env.ex.on_stop_all_in_txn()
    assert set(ids) == {env.card.id, second.id}
    env.smtp.fail = None
    env.clock["t"] += 300
    await env.ex.sweep()
    assert env.smtp.sent == []
    assert {env.ledger.get(i)["status"] for i in (env.action_id, second.data["action_id"])} == {"void"}


async def test_stop_during_send_then_connect_failure_is_not_requeued(ex):
    """已经领取、正在连服务器时你说了"全部停下"；接着连不上（信没交出去）——不能回到队列等重试。"""
    env = ex
    real_send = env.smtp.send

    async def stop_then_fail(*a, **kw):
        with transaction(env.conn):
            void_open_actions_in_txn(env.conn, None)
        raise SmtpBeforeData("connect")

    env.smtp.send = stop_then_fail
    await env.cards.answer(env.card.id, "approve", "client")
    await settle()
    assert env.ledger.get(env.action_id)["status"] == "void"
    env.smtp.send = real_send
    env.clock["t"] += 300
    await env.ex.sweep(resume=True)
    await settle()
    assert env.smtp.sent == []


async def test_expired_reasked_exactly_once(ex):
    """过期的审批：run 先碰到、sweep 后碰到，或者两边同时碰到，都只换出一张新卡。"""
    env = ex
    env.smtp.fail = "connect"
    await env.cards.answer(env.card.id, "approve", "client")
    await settle()
    env.clock["t"] += 86400 + 1
    await asyncio.gather(env.ex.run(env.action_id), env.ex.sweep())
    await env.ex.sweep()
    new = [c for c in env.cards.open_cards() if c.kind == "mail_send"]
    assert len(new) == 1 and new[0].id != env.card.id
    assert env.ledger.get(env.action_id)["status"] == "prepared"
    assert env.conn.execute(
        "SELECT count(*) FROM approvals WHERE action_id=? AND void_reason='expired'",
        (env.action_id,),
    ).fetchone()[0] == 1


async def test_restart_while_paused_all_does_not_send(ex):
    """已同意 → 全部暂停 → 重启：恢复不能绕过暂停；点继续以后才发。"""
    env = ex
    with transaction(env.conn):
        env.approvals.approve_in_txn(env.card.id, "client")
    env.settings.set("system.paused_all", {"by": "user", "reason": "pause_all", "at": "x"})
    await env.ex.recover()
    await settle()
    assert env.smtp.sent == [] and env.ledger.get(env.action_id)["status"] == "approved"
    assert sum("全部暂停中" in t for t in outgoing_texts(env.conn)) == 1
    await env.ex.run(env.action_id)
    assert sum("全部暂停中" in t for t in outgoing_texts(env.conn)) == 1
    env.settings.set("system.paused_all", None)
    env.clock["t"] += 61
    await env.ex.sweep()
    await settle()
    assert len(env.smtp.sent) == 1


async def test_continue_runs_approved_immediately(ex):
    """暂停期间点了同意；点"继续"后 sweep(resume=True) 立刻发，不等 60 秒、不等下一圈。"""
    env = ex
    env.settings.set("system.paused_all", {"by": "user", "reason": "pause_all", "at": "x"})
    await env.cards.answer(env.card.id, "approve", "client")
    await settle()
    assert env.smtp.sent == []
    env.settings.set("system.paused_all", None)
    await env.ex.sweep(resume=True)
    await settle()
    assert len(env.smtp.sent) == 1


async def test_pause_all_holds_retries(ex):
    env = ex
    env.smtp.fail = "connect"
    await env.cards.answer(env.card.id, "approve", "client")
    await settle()
    env.settings.set("system.paused_all", {"by": "user", "reason": "pause_all", "at": "x"})
    env.smtp.fail = None
    env.clock["t"] += 300
    await env.ex.sweep()
    assert env.smtp.sent == []
    env.settings.set("system.paused_all", None)
    await env.ex.sweep()
    await settle()
    assert len(env.smtp.sent) == 1


async def test_edit_asks_for_a_sentence(ex):
    env = ex
    await env.cards.answer(env.card.id, "edit", "client")
    await settle()
    assert env.smtp.sent == [] and env.ledger.get(env.action_id)["status"] == "void"
    assert any("说一句要怎么改" in t for t in outgoing_texts(env.conn))
