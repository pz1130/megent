# tests/mail/test_trash.py
import asyncio
import json
from agentscope.message import ToolResultState
import pytest
from megent.db import transaction
from megent.drawers import Drawer
from megent.exam.holdout import ExamBank
from megent.mail.index import MailIndex
from megent.mail.outbound import TrashExecutor
from megent.mail.tools import MailTools
from megent.tasks.store import TaskState as S
from tests.fakes import raw_mail
from tests.mail.conftest import outgoing_texts


@pytest.fixture
async def tr(outbound, materials):
    env = outbound
    env.box.folders["INBOX"]["msgs"][2] = raw_mail("ad@x", "促销", "买买买", frm="shop@x.com", to="alex@example.com")
    await env.sync.sync_account("n163")
    tools = MailTools(
        env.conn, env.settings, env.sync, MailIndex(env.conn), env.ledger,
        ExamBank(env.conn, materials), env.home, env.out._redactor,
    )
    env.ex = TrashExecutor(
        env.conn, env.settings, env.ledger, env.approvals, env.cards, env.notifier,
        tools, env.approvals._payloads, clock=lambda: env.clock["t"],
    )
    env.ex.register(env.cards)
    env.ad = env.conn.execute("SELECT seq FROM mail_messages WHERE message_id='ad@x'").fetchone()[0]
    return env


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


async def test_trash_card_lists_each_and_moves_after_approval(tr):
    env = tr
    out = await env.out.prepare_trash(
        env.lease, env.cfg, {"mail_ids": [env.ad, env.seq], "reason": "清理", "plan_step": 1}, 3
    )
    assert "已出审批卡" in out.text
    card = env.cards.open_cards()[0]
    prompt = env.cards.client_view(card.id)["prompt"]
    assert card.kind == "mail_trash" and "2 封邮件" in prompt and "《促销》" in prompt and "《报价》" in prompt
    assert "能找回" in prompt and "放手" not in prompt
    assert env.box.moved == []
    await env.cards.answer(card.id, "approve", "client")
    await settle()
    assert set(env.box.folders["已删除"]["msgs"]) and len(env.box.folders["已删除"]["msgs"]) == 2
    assert 2 not in env.box.folders["INBOX"]["msgs"]
    assert any("已把 2 封邮件移到" in t for t in outgoing_texts(env.conn))


async def test_trash_asks_every_time_even_after_approvals(tr):
    env = tr
    for _ in range(3):
        await env.out.prepare_trash(env.lease, env.cfg, {"mail_ids": [env.ad], "reason": "清理", "plan_step": 1}, 3)
        card = [c for c in env.cards.open_cards() if c.kind == "mail_trash"][0]
        await env.cards.answer(card.id, "decline", "client")
    await env.out.prepare_trash(env.lease, env.cfg, {"mail_ids": [env.ad], "reason": "清理", "plan_step": 1}, 4)
    assert [c.kind for c in env.cards.open_cards()] == ["mail_trash"]


async def test_list_changed_after_card_is_voided(tr):
    env = tr
    await env.out.prepare_trash(env.lease, env.cfg, {"mail_ids": [env.ad], "reason": "清理", "plan_step": 1}, 3)
    card = env.cards.open_cards()[0]
    aid = card.data["action_id"]
    f = env.home.outbound_dir / str(aid) / "payload.json"
    payload = json.loads(f.read_text())
    payload["items"].append({**payload["items"][0], "seq": env.seq, "message_id": "orig@x"})
    f.write_text(json.dumps(payload))
    await env.cards.answer(card.id, "approve", "client")
    await settle()
    assert env.box.moved == [] and 2 in env.box.folders["INBOX"]["msgs"]


async def test_plain_move_to_trash_still_refused(tr):
    env = tr
    out = await env.ex._mail_tools.move(env.lease, env.cfg, {"mail_id": env.ad, "folder": "已删除"}, 9)
    assert out.state == ToolResultState.ERROR and 2 in env.box.folders["INBOX"]["msgs"]


async def test_mail_changed_since_card_is_not_moved(tr):
    env = tr
    await env.out.prepare_trash(env.lease, env.cfg, {"mail_ids": [env.ad], "reason": "清理", "plan_step": 1}, 3)
    card = env.cards.open_cards()[0]
    env.conn.execute("UPDATE mail_messages SET uid=uid+100 WHERE seq=?", (env.ad,))
    await env.cards.answer(card.id, "approve", "client")
    await settle()
    assert 2 in env.box.folders["INBOX"]["msgs"] and env.box.folders["已删除"]["msgs"] == {}


async def test_trash_approved_while_paused_runs_after_continue(tr):
    env = tr
    await env.out.prepare_trash(env.lease, env.cfg, {"mail_ids": [env.ad], "reason": "清理", "plan_step": 1}, 3)
    card = env.cards.open_cards()[0]
    env.settings.set("system.paused_all", {"by": "user", "reason": "pause_all", "at": "x"})
    await env.cards.answer(card.id, "approve", "client")
    await env.ex.recover()
    await settle()
    assert 2 in env.box.folders["INBOX"]["msgs"]
    env.settings.set("system.paused_all", None)
    await env.ex.sweep(resume=True)
    await settle()
    assert 2 not in env.box.folders["INBOX"]["msgs"]


async def test_trash_expired_approval_reasked_by_sweep(tr):
    env = tr
    await env.out.prepare_trash(env.lease, env.cfg, {"mail_ids": [env.ad], "reason": "清理", "plan_step": 1}, 3)
    card = env.cards.open_cards()[0]
    env.settings.set("system.paused_all", {"by": "user", "reason": "pause_all", "at": "x"})
    await env.cards.answer(card.id, "approve", "client")
    env.clock["t"] += 86400 + 1
    await env.ex.sweep()
    new = [c for c in env.cards.open_cards() if c.kind == "mail_trash"]
    assert len(new) == 1 and new[0].id != card.id


async def test_server_rebuilt_folder_not_moved(tr):
    """服务器重建了收件箱（UIDVALIDITY 变了），缓存还没跟上：同一个 UID 可能已经是另一封，不能删。"""
    env = tr
    await env.out.prepare_trash(env.lease, env.cfg, {"mail_ids": [env.ad], "reason": "清理", "plan_step": 1}, 3)
    card = env.cards.open_cards()[0]
    env.box.folders["INBOX"]["uidvalidity"] = 2
    await env.cards.answer(card.id, "approve", "client")
    await settle()
    assert 2 in env.box.folders["INBOX"]["msgs"] and env.box.folders["已删除"]["msgs"] == {}
    assert env.ledger.get(card.data["action_id"])["status"] == "failed"


async def test_uid_now_holds_another_mail_not_moved(tr):
    """UIDVALIDITY 没变，但这个 UID 上的信换了（Message-ID 对不上）：不删。"""
    env = tr
    await env.out.prepare_trash(env.lease, env.cfg, {"mail_ids": [env.ad], "reason": "清理", "plan_step": 1}, 3)
    card = env.cards.open_cards()[0]
    env.box.folders["INBOX"]["msgs"][2] = raw_mail("boss@x", "重要", "别删我", frm="boss@x.com", to="alex@example.com")
    await env.cards.answer(card.id, "approve", "client")
    await settle()
    assert b"boss@x" in env.box.folders["INBOX"]["msgs"][2] and env.box.folders["已删除"]["msgs"] == {}


async def test_recover_copy_done_but_original_still_there_is_not_ok(tr):
    """复制进了垃圾箱、还没清除原件就崩溃：两边都有，不能记成删好了。"""
    env = tr
    await env.out.prepare_trash(env.lease, env.cfg, {"mail_ids": [env.ad], "reason": "清理", "plan_step": 1}, 3)
    card = env.cards.open_cards()[0]
    with transaction(env.conn):
        apid = env.approvals.approve_in_txn(card.id, "client")
        env.approvals.claim_in_txn(apid)
    env.box.folders["已删除"]["msgs"][1] = env.box.folders["INBOX"]["msgs"][2]
    await env.ex.recover()
    await settle()
    aid = card.data["action_id"]
    assert env.ledger.get(aid)["status"] == "unknown"
    assert 2 in env.box.folders["INBOX"]["msgs"] and len(env.box.folders["已删除"]["msgs"]) == 1
    assert any("确认不了" in t and "《促销》" in t for t in outgoing_texts(env.conn))


async def test_recover_moved_cleanly_is_ok(tr):
    env = tr
    await env.out.prepare_trash(env.lease, env.cfg, {"mail_ids": [env.ad], "reason": "清理", "plan_step": 1}, 3)
    card = env.cards.open_cards()[0]
    with transaction(env.conn):
        apid = env.approvals.approve_in_txn(card.id, "client")
        env.approvals.claim_in_txn(apid)
    env.box.folders["已删除"]["msgs"][1] = env.box.folders["INBOX"]["msgs"].pop(2)
    await env.ex.recover()
    assert env.ledger.get(card.data["action_id"])["status"] == "ok"


async def test_mail_from_other_drawer_refused(tr, tasks, history):
    env = tr
    b = tasks.create(history.new_session("b"), "工作", "client", drawer=Drawer.WORK, prompt_version="stage3-1")
    tasks.transition(b.id, S.RUNNING, "s")
    out = await env.out.prepare_trash(
        tasks.issue_lease(b.id), tasks.config(b.id), {"mail_ids": [env.ad], "reason": "x", "plan_step": 1}, 1
    )
    assert out.state == ToolResultState.ERROR and env.cards.open_cards() == []
