# tests/exam/test_sent_swap.py
import asyncio

import pytest

from megent import aio
from megent.cards import CardService
from megent.exam.sent_swap import CARD_KIND, SentSwap
from megent.outbox import Notifier
from tests.fakes import FakeImap, FakeKeychain, raw_mail

BODY = "王总您好：\n" + "关于本次审计的回复意见，我们逐条说明如下。" * 12


async def _push(model, payload):
    pass


async def _until(pred, tries=400):
    for _ in range(tries):
        if pred():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition never became true")


async def _approve(swap):
    """你点"跑"：答掉估计卡，等起的后台基线做完。"""
    (card,) = [c for c in swap.cards.open_cards() if c.kind == CARD_KIND]
    await swap.cards.answer(card.id, "run", via="client")
    await _until(lambda: not aio._live)


@pytest.fixture
async def env(conn, settings, materials, redactor):
    from megent.exam.holdout import ExamBank
    from megent.harness.budget import Budget
    from megent.mail.index import MailIndex
    from megent.mail.sync import MailSync
    settings.set("mail.accounts", [{"name": "qq", "imap_host": "h", "imap_port": 993, "smtp_host": "h",
                                    "smtp_port": 465, "username": "alex@example.org"}])
    msgs = {i: raw_mail(f"s{i}@qq.com", f"主题{i}", BODY + str(i), frm="alex@example.org", to=f"p{i}@d{i % 4}.com",
                        date="Tue, 03 Nov 2025 09:00:00 +0000") for i in range(1, 26)}
    box = FakeImap({"INBOX": {"flags": "", "uidvalidity": 1, "msgs": {}},
                    "Sent": {"flags": "\\Sent", "uidvalidity": 1, "msgs": msgs}})
    sync = MailSync(conn, settings, FakeKeychain({"mail:qq": "c"}), MailIndex(conn), session_factory=lambda: box)
    await sync.sync_account("qq")
    exam = ExamBank(conn, materials)
    runs = []

    class Runner:
        def label(self): return "stage1-1|anthropic/m1"
        async def run(self, label=None, purpose=None, *, before_call=None):
            runs.append((label, purpose)); return f"run{len(runs)}"
    notifier = Notifier(conn, lambda: [], _push, redactor=redactor)
    cards = CardService(conn, notifier, _push)
    swap = SentSwap(conn, settings, sync, exam, Runner(), Budget(conn, settings), cards=cards, notifier=notifier)
    return swap, exam, runs, conn, box


async def test_two_refill_entries_at_once_make_one_replacement(env):
    """同步循环和读邮件后的后台补题同时触发：同一道作废题只补一道，同一封邮件不被用两次。"""
    swap, exam, runs, conn, box = env
    await swap.swap()
    mid = conn.execute("SELECT message_id FROM exam_items WHERE kind='email' AND status='active' LIMIT 1").fetchone()[0]
    old_id = conn.execute("SELECT id FROM exam_items WHERE message_id=?", (mid,)).fetchone()[0]
    exam.guard_message_id(mid)
    real = box.fetch_raw
    async def slow(uids):
        await asyncio.sleep(0.01)
        return await real(uids)
    box.fetch_raw = slow
    assert sorted(await asyncio.gather(swap.refill_pending(), swap.refill_pending())) == [0, 1]
    assert conn.execute("SELECT count(*) FROM exam_items WHERE replaces=?", (old_id,)).fetchone()[0] == 1
    dup = conn.execute("SELECT message_id, count(*) FROM exam_items WHERE message_id IS NOT NULL"
                       " GROUP BY message_id HAVING count(*) > 1").fetchall()
    assert dup == []


async def test_baseline_second_run_fails_then_resumes_without_reswapping(env):
    """换题完成、你点了"跑"、第二遍基线断网 → 下次同步只补第二遍，不再换题。"""
    swap, exam, runs, conn, box = env
    done = []
    class Flaky:
        failed = False
        def label(self): return "stage1-1|anthropic/m1"
        async def run(self, label=None, purpose=None, *, before_call=None):
            if len(done) == 1 and not Flaky.failed:
                Flaky.failed = True
                raise ConnectionError("断网")
            done.append(purpose); return f"run{len(done)}"
    swap.runner = Flaky()
    assert await swap.swap() == 20 and done == []                    # 你还没点"跑"，一遍都不跑
    await _approve(swap)
    assert done == ["baseline_sent"]                                 # 第一遍做完，第二遍断网
    items = {r[0] for r in conn.execute("SELECT id FROM exam_items WHERE status='active' AND message_id IS NOT NULL")}
    assert await swap.swap() == 0 and done == ["baseline_sent", "baseline_sent"]
    assert items == {r[0] for r in conn.execute("SELECT id FROM exam_items WHERE status='active' AND message_id IS NOT NULL")}
    assert await swap.swap() == 0 and len(done) == 2


async def test_swap_replaces_email_items_and_runs_baseline_twice(env):
    swap, exam, runs, conn, box = env
    conn.execute("INSERT INTO exam_items (id, kind, material_id, lang, group_key, drawer, prompt, reference, status, created_at)"
                 " VALUES ('old1', 'email', 'mat1', 'zh', 'g', 'personal', '{}', 'r', 'active', 'x')")
    assert await swap.swap() == 20
    assert conn.execute("SELECT status FROM exam_items WHERE id='old1'").fetchone()[0] == "void"
    new = conn.execute("SELECT count(*) FROM exam_items WHERE kind='email' AND status='active' AND message_id IS NOT NULL").fetchone()[0]
    assert new == 20
    assert runs == []                                                # 先问你，没有"跑"就不派发
    await _approve(swap)
    assert runs == [("stage1-1|anthropic/m1", "baseline_sent")] * 2
    assert await swap.swap() == 0                                    # 只换一次


async def test_not_enough_sent_mail_waits(env, conn):
    swap, exam, runs, conn, box = env
    conn.execute("UPDATE mail_messages SET gone=1 WHERE seq > 10")
    assert await swap.swap() == 0 and runs == []


async def test_swap_only_counts_unique_messages(env):
    swap, exam, runs, conn, box = env
    messages = box.folders["Sent"]["msgs"]
    for uid in range(21, 46):
        messages[uid] = messages[1]
    # Reset the folder so sync picks up its new contents, including replacements of previously seen UIDs.
    box.folders["Sent"]["uidvalidity"] += 1
    await swap.sync.sync_account("qq")
    assert await swap.swap() == 20
    assert conn.execute("SELECT count(DISTINCT message_id) FROM exam_items WHERE status='active'").fetchone() == (20,)


async def test_forget_during_fetch_retries_with_current_sources(env):
    swap, exam, runs, conn, box = env
    real_fetch = box.fetch_raw

    async def forget_during_fetch(uids):
        raw = await real_fetch(uids)
        conn.execute("UPDATE forget_epoch SET n=n+1 WHERE id=1")
        return raw

    box.fetch_raw = forget_during_fetch
    assert await swap.swap() == 0 and exam.items() == []
    box.fetch_raw = real_fetch
    assert await swap.swap() == 20


async def test_mail_used_for_learning_is_not_selected_for_exam(env, redactor):
    from megent.mail.learn import DraftsOut

    swap, exam, runs, conn, box = env
    drafts = DraftsOut(conn, redactor)
    draft = drafts.mail("t1", "personal", "qq", "s1@qq.com", None, ["p1@d1.com"], "主题1", "原稿")
    (seq,) = conn.execute("SELECT seq FROM mail_messages WHERE message_id='s2@qq.com'").fetchone()
    drafts.close(draft, "compared", final_ref=str(seq), final_body="改稿")
    assert {row["message_id"] for row in swap.candidates()}.isdisjoint({"s1@qq.com", "s2@qq.com"})


async def test_finished_baseline_pass_survives_crash_before_marker(env):
    swap, exam, runs, conn, box = env
    assert await swap.swap() == 20
    label = swap.runner.label()
    conn.execute("INSERT INTO exam_runs (id, label, started_at, finished_at, purpose)"
                 " VALUES ('first', ?, 'x', 'y', 'baseline_sent')", (label,))
    await _approve(swap)
    assert runs == [(label, "baseline_sent")]


async def test_contact_replaces_from_sent(env):
    swap, exam, runs, conn, box = env
    await swap.swap()
    mid = conn.execute("SELECT message_id FROM exam_items WHERE kind='email' AND status='active' LIMIT 1").fetchone()[0]
    old_id = conn.execute("SELECT id FROM exam_items WHERE message_id=?", (mid,)).fetchone()[0]
    exam.guard_message_id(mid)                                        # 同步：只作废、记待办
    assert conn.execute("SELECT status FROM exam_items WHERE id=?", (old_id,)).fetchone()[0] == "void"
    assert conn.execute("SELECT kind FROM exam_events WHERE item_id=? ORDER BY id DESC", (old_id,)).fetchone()[0] == "replace_pending"
    assert conn.execute("SELECT 1 FROM exam_items WHERE replaces=?", (old_id,)).fetchone() is None
    assert await swap.refill_pending() == 1                           # 异步补上
    new = conn.execute("SELECT message_id FROM exam_items WHERE replaces=? AND status='active'", (old_id,)).fetchone()
    assert new is not None and new[0] != mid
    assert await swap.refill_pending() == 0                           # 了结了，不重复补
