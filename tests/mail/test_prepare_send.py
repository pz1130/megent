# tests/mail/test_prepare_send.py
import json
from agentscope.message import ToolResultState
from megent.drawers import Drawer
from megent.mail.outbound import find_commitments
from megent.tasks.store import TaskState as S
from tests.mail.conftest import outgoing_texts


def args(env, **kw):
    return {"to": ["a@x.com"], "subject": "报价", "body": "您好，报价见附件。\n我会在周五前把合同发给您。",
            "reply_to_mail_id": env.seq, "plan_step": 2, **kw}


async def test_prepare_records_action_and_shows_card(outbound):
    env = outbound
    out = await env.out.prepare_send(env.lease, env.cfg, args(env), 7)
    assert "已出审批卡（动作 #" in out.text and "用户同意后由程序发出" in out.text
    a = env.conn.execute("SELECT id, kind, status, plan_step, channel, content FROM actions").fetchone()
    assert a[1:5] == ("mail_send", "prepared", 2, "smtp")
    content = json.loads(a[5])
    assert content["from"] == "alex@example.com" and content["in_reply_to"] == "orig@x"
    assert content["subject"] == "Re: 报价" and content["message_id"].endswith("@example.com")
    card = env.cards.open_cards()[0]
    assert card.kind == "mail_send" and card.data["action_id"] == a[0] and card.data["drawer"] == "personal"
    view = env.cards.client_view(card.id)
    assert "收件人：a@x.com" in view["prompt"] and "主题：Re: 报价" in view["prompt"]
    assert "⚠ 信里替你答应了：我会在周五前把合同发给您" in view["prompt"]
    assert [o["id"] for o in view["options"]] == ["approve", "edit", "decline"]
    assert env.smtp.sent == []                                   # 准备不等于发


async def test_attachments_are_copied_and_hashed(outbound):
    env = outbound
    env.files.files["报价.pdf"] = b"%PDF-1"
    await env.out.prepare_send(env.lease, env.cfg, args(env, attachments=["报价.pdf"]), 7)
    content = json.loads(env.conn.execute("SELECT content FROM actions").fetchone()[0])
    att = content["attachments"][0]
    assert att["name"] == "报价.pdf" and att["size"] == 6 and len(att["sha256"]) == 64
    assert (env.home.outbound_dir / str(env.conn.execute("SELECT id FROM actions").fetchone()[0]) / "报价.pdf").read_bytes() == b"%PDF-1"
    assert "附件：报价.pdf" in env.cards.client_view(env.cards.open_cards()[0].id)["prompt"]


async def test_missing_attachment_or_secret_refused(outbound):
    env = outbound
    out = await env.out.prepare_send(env.lease, env.cfg, args(env, attachments=["没有.pdf"]), 7)
    assert out.state == ToolResultState.ERROR and "没有.pdf" in out.text
    out = await env.out.prepare_send(env.lease, env.cfg, args(env, body="key sk-ant-api03-" + "A" * 40), 8)
    assert out.state == ToolResultState.ERROR and "密钥" in out.text
    assert env.conn.execute("SELECT count(*) FROM actions").fetchone()[0] == 0


async def test_new_version_supersedes_old_card(outbound):
    env = outbound
    await env.out.prepare_send(env.lease, env.cfg, args(env), 7)
    first = env.cards.open_cards()[0].id
    await env.out.prepare_send(env.lease, env.cfg, args(env, body="改过的正文"), 8)
    assert [c.id for c in env.cards.open_cards()] != [first] and len(env.cards.open_cards()) == 1
    assert env.approvals.for_card(first)["void_reason"] == "superseded"


async def test_stop_while_checking_mailbox_leaves_nothing(outbound):
    """等邮箱同步（查你是不是已经回了）的时候你点了停：不建动作、不出卡、暂存的附件删掉。"""
    env = outbound
    env.files.files["报价.pdf"] = b"%PDF-1"
    real_find = env.out._selfdone.find

    async def find_then_stop(*a, **kw):
        env.tasks.invalidate(env.t.id)                                # 正在查的时候，任务被停
        return await real_find(*a, **kw)

    env.out._selfdone.find = find_then_stop
    await env.out.prepare_send(env.lease, env.cfg, args(env, attachments=["报价.pdf"]), 7)
    assert env.conn.execute("SELECT count(*) FROM actions").fetchone()[0] == 0
    assert env.cards.open_cards() == []
    staging = env.home.outbound_dir / ".staging"
    assert not staging.exists() or list(staging.iterdir()) == []


async def test_same_attachment_name_twice_refused(outbound):
    env = outbound
    env.files.files["a/report.pdf"] = b"A"
    env.files.files["b/report.pdf"] = b"B"
    out = await env.out.prepare_send(env.lease, env.cfg, args(env, attachments=["a/report.pdf", "b/report.pdf"]), 7)
    assert out.state == ToolResultState.ERROR and "report.pdf" in out.text
    assert env.conn.execute("SELECT count(*) FROM actions").fetchone()[0] == 0


async def test_same_recipient_different_subject_are_two_letters(outbound):
    """同一个任务给同一个人分别发"报价"和"合同"：第二封不能作废第一封。"""
    env = outbound
    await env.out.prepare_send(env.lease, env.cfg, args(env, reply_to_mail_id=None, subject="报价"), 7)
    await env.out.prepare_send(env.lease, env.cfg, args(env, reply_to_mail_id=None, subject="合同",
                                                         body="合同见附件"), 8)
    assert len([c for c in env.cards.open_cards() if c.kind == "mail_send"]) == 2


async def test_replaces_supersedes_even_with_new_subject(outbound):
    env = outbound
    await env.out.prepare_send(env.lease, env.cfg, args(env, reply_to_mail_id=None, subject="报价"), 7)
    first = env.cards.open_cards()[0].id
    old_id = env.approvals.for_card(first)["action_id"]
    await env.out.prepare_send(env.lease, env.cfg, args(env, reply_to_mail_id=None, subject="报价（修订）",
                                                         body="改过的", replaces=old_id), 8)
    assert len(env.cards.open_cards()) == 1 and env.approvals.for_card(first)["void_reason"] == "superseded"
    bad = await env.out.prepare_send(env.lease, env.cfg, args(env, body="x", replaces=99999), 9)
    assert bad.state == ToolResultState.ERROR and "#99999" in bad.text


async def test_followup_task_supersedes_parent_card(outbound):
    """交付以后你说"改一下"：新起的接着做任务出了新版，原任务的旧卡要作废，不能两张都能点"发"。"""
    env = outbound
    await env.out.prepare_send(env.lease, env.cfg, args(env), 7)
    first = env.cards.open_cards()[0].id
    env.tasks.transition(env.t.id, S.DONE, "delivered")
    t2 = env.tasks.create(env.history.new_session("y"), "改一下", "client", drawer=Drawer.PERSONAL,
                          prompt_version="stage3-1", open_groups=["mail", "mail_out"], follows_task=env.t.id)
    env.tasks.transition(t2.id, S.RUNNING, "s")
    out = await env.out.prepare_send(env.tasks.issue_lease(t2.id), env.tasks.config(t2.id),
                                     args(env, body="改过的正文"), 1)
    assert "已出审批卡" in out.text
    assert [c.data["action_id"] for c in env.cards.open_cards()] != [env.approvals.for_card(first)["action_id"]]
    assert len(env.cards.open_cards()) == 1 and env.approvals.for_card(first)["void_reason"] == "superseded"
    old = env.approvals.for_card(first)["action_id"]
    assert env.conn.execute("SELECT status FROM actions WHERE id=?", (old,)).fetchone()[0] == "void"


def test_related_tasks_walks_the_chain(outbound):
    env = outbound
    from megent.mail.outbound import related_tasks
    t2 = env.tasks.create(env.history.new_session("y"), "改", "client", drawer=Drawer.PERSONAL, follows_task=env.t.id)
    t3 = env.tasks.create(env.history.new_session("z"), "再改", "client", drawer=Drawer.PERSONAL, follows_task=t2.id)
    other = env.tasks.create(env.history.new_session("w"), "别的", "client", drawer=Drawer.PERSONAL)
    assert set(related_tasks(env.conn, t3.id)) == {env.t.id, t2.id, t3.id}
    assert set(related_tasks(env.conn, env.t.id)) == {env.t.id, t2.id, t3.id}
    assert related_tasks(env.conn, other.id) == [other.id]


async def test_already_replied_before_card(outbound):
    env = outbound
    from tests.mail.test_selfdone import mail
    env.box.folders["已发送"]["msgs"][9] = mail("mine@163.com", "Re: 报价", "我已经回过了", to="a@x.com",
                                               in_reply_to="orig@x", date="Sat, 21 Nov 2099 12:00:00 +0800")
    out = await env.out.prepare_send(env.lease, env.cfg, args(env), 7)
    assert "用户已经自己回了这封" in out.text and env.cards.open_cards() == []
    assert env.conn.execute("SELECT status FROM actions").fetchone()[0] == "self_done"


async def test_retry_reuses_action_and_message_id(outbound):
    env = outbound
    await env.out.prepare_send(env.lease, env.cfg, args(env), 7)
    first = env.conn.execute("SELECT id, content FROM actions").fetchone()
    card = env.cards.open_cards()[0]
    out = await env.out.prepare_send(env.lease, env.cfg, args(env), 8)       # 原样再调一次
    assert "已出审批卡" in out.text and len(env.cards.open_cards()) == 1
    await env.cards.answer(card.id, "decline", "client")
    await env.out.prepare_send(env.lease, env.cfg, args(env), 9)             # 你说不发以后又原样准备
    rows = env.conn.execute("SELECT id, content FROM actions").fetchall()
    assert len(rows) == 1 and json.loads(rows[0][1])["message_id"] == json.loads(first[1])["message_id"]


async def test_already_sent_elsewhere_not_prepared_again(outbound, tasks, history):
    env = outbound
    await env.out.prepare_send(env.lease, env.cfg, args(env), 7)
    aid = env.conn.execute("SELECT id FROM actions").fetchone()[0]
    env.ledger.mark_approved(aid, "c_x"); env.ledger.mark_sent(aid); env.ledger.mark_ok(aid, "250")
    t2 = tasks.create(history.new_session("y"), "接着做", "client", drawer=Drawer.PERSONAL, prompt_version="stage3-1")
    tasks.transition(t2.id, S.RUNNING, "s")
    out = await env.out.prepare_send(tasks.issue_lease(t2.id), tasks.config(t2.id), args(env), 1)
    assert out.state == ToolResultState.ERROR and "已经发过" in out.text


async def test_payload_holds_the_original(outbound):
    env = outbound
    await env.out.prepare_send(env.lease, env.cfg, args(env, body="密码提示：先不要转发"), 7)
    aid = env.conn.execute("SELECT id FROM actions").fetchone()[0]
    assert json.loads((env.home.outbound_dir / str(aid) / "payload.json").read_text())["body"] == "密码提示：先不要转发"


async def test_long_body_truncated_on_card(outbound):
    env = outbound
    await env.out.prepare_send(env.lease, env.cfg, args(env, body="字" * 5000), 7)
    prompt = env.cards.client_view(env.cards.open_cards()[0].id)["prompt"]
    assert "全文 5000 字" in prompt and prompt.count("字") < 3100


def test_commitments():
    assert find_commitments("好的。我会在周五前把合同发给您。谢谢") == ["我会在周五前把合同发给您"]
    assert find_commitments("We'll send the signed copy by Friday. Thanks") == ["We'll send the signed copy by Friday"]
    assert find_commitments("附件是报价。") == []
