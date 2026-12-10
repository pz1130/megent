# tests/exam/test_sent_swap_rules.py
"""换题的其余规则：花费先出卡（有没有每月上限都出）、"跑"和"不跑"、估计的金额和"两遍"一致、估计包括写稿提示、
实际花费超过估计 1.5 倍就停下来问、一遍连续失败有次数上限、正文长度门槛、候选的筛选、补题没挑到和断网、核对身份、
回复的上文和脱敏、读邮件后早点补、后台刷新一次只跑一个、基线 purpose 写进 exam_runs。"""
import asyncio
import json
import random
from email.message import EmailMessage
from types import SimpleNamespace

from megent import aio
from megent.cards import CardService
from megent.db import now_iso
from megent.exam.holdout import ExamBank
from megent.exam.run import ExamRunner
from megent.exam.sent_swap import BASELINE_MARK, CARD_KIND, PAUSE_KIND, SentSwap
from megent.harness.budget import Budget
from megent.harness.limits import COST_GUARD, EXAM_BASELINE_MAX_ATTEMPTS, EXAM_SENT_MIN_BODY_CHARS
from megent.history.search import HistorySearch
from megent.i18n import fmt_number, t
from megent.mail.index import MailIndex
from megent.mail.sync import MailSync
from megent.mail.tools import MailTools
from megent.memory.recall import Recall
from megent.models.background import BgResult
from megent.models.gateway import ModelUnavailable
from megent.outbox import Notifier
from tests.fakes import FakeBg, FakeImap, FakeKeychain, raw_mail

BODY = "王总您好：\n" + "关于本次审计的回复意见，我们逐条说明如下。" * 12
ACCOUNT = {"name": "qq", "imap_host": "h", "imap_port": 993, "smtp_host": "h", "smtp_port": 465,
           "username": "alex@example.org"}
LABEL = "stage1-1|anthropic/m1"
SCORE = {"format": 4, "length": 3, "tone": 4, "wording": 3, "language": 5, "content": 4}


async def _push(model, payload):
    pass


class _Runner:
    """不调模型的替身：只记下每次派发的标签和目的。"""
    def __init__(self):
        self.runs = []

    def label(self):
        return LABEL

    async def run(self, label=None, purpose=None, *, before_call=None):
        self.runs.append((label, purpose))
        return f"run{len(self.runs)}"


def _offline():
    return ModelUnavailable(cause="http_503", text_key="health.model_failing", params={"reason": "http_503"})


class _Bg:
    """后台模型替身：写稿和判分都数次数。down 时两者都抛 fail()；判分数到 ok_scores 以后也抛 fail()。"""
    def __init__(self, ok_scores=10**9, fail=_offline):
        self.ok_scores, self.fail, self.down = ok_scores, fail, False
        self.writes = self.scores = 0

    async def complete(self, job, template_version, system, user, slot=None):
        if self.down:
            raise self.fail()
        self.writes += 1
        return BgResult(f"稿子{self.writes}", 100, 20, "p", "m")

    async def complete_json(self, job, template_version, system, user, schema, slot=None):
        self.scores += 1
        if self.down or self.scores > self.ok_scores:
            raise self.fail()
        return dict(SCORE), BgResult("{}", 100, 20, "p", "m")

    def cancel_job(self, prefix):
        return 0


def _sent(body=BODY, n=25):
    return {i: raw_mail(f"s{i}@qq.com", f"主题{i}", body + str(i), frm="alex@example.org", to=f"p{i}@d{i % 4}.com",
                        date="Tue, 03 Nov 2025 09:00:00 +0000") for i in range(1, n + 1)}


def _sent_exact(chars):
    """每封的正文（norm_text 之后）正好 chars 字，不再接编号。"""
    return {i: raw_mail(f"s{i}@qq.com", f"主题{i}", "甲" * chars, frm="alex@example.org", to=f"p{i}@d{i % 4}.com",
                        date="Tue, 03 Nov 2025 09:00:00 +0000") for i in range(1, 26)}


def _reply(mid, subject, body, reply_to, frm, to):
    m = EmailMessage()
    m["Message-ID"], m["In-Reply-To"] = f"<{mid}>", f"<{reply_to}>"
    m["Subject"], m["From"], m["To"] = subject, frm, to
    m["Date"] = "Tue, 03 Nov 2025 09:00:00 +0000"
    m.set_content(body)
    return m.as_bytes()


async def _until(pred, tries=400):
    for _ in range(tries):
        if pred():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition never became true")


async def _quiet():
    """等提交以后起的后台任务（基线、补题）都做完。"""
    await _until(lambda: not aio._live)


async def world(conn, settings, materials, redactor, *, sent=None, inbox=None, budget=None, cards=True):
    settings.set("mail.accounts", [ACCOUNT])
    if budget is not None:
        settings.set("budget.monthly", budget)
    box = FakeImap({"INBOX": {"flags": "", "uidvalidity": 1, "msgs": inbox or {}},
                    "Sent": {"flags": "\\Sent", "uidvalidity": 1, "msgs": sent or _sent()}})
    sync = MailSync(conn, settings, FakeKeychain({"mail:qq": "c"}), MailIndex(conn), session_factory=lambda: box)
    await sync.sync_account("qq")
    notifier = Notifier(conn, lambda: [], _push, redactor=redactor)
    cards_svc = CardService(conn, notifier, _push) if cards else None
    exam = ExamBank(conn, materials)
    runner = _Runner()
    swap = SentSwap(conn, settings, sync, exam, runner, Budget(conn, settings), cards=cards_svc, notifier=notifier)
    return SimpleNamespace(box=box, sync=sync, exam=exam, runner=runner, swap=swap, cards=cards_svc)


def _real_runner(w, conn, settings, materials, memory, history, bg):
    """换成真的 ExamRunner，后台模型用替身 bg：这样才看得见逐题记下的进度和派发次数。"""
    recall = Recall(conn, memory, HistorySearch(conn), materials, history)
    runner = ExamRunner(conn, w.exam, bg, recall, memory, materials, settings, w.cards, w.swap.notifier,
                        rng=random.Random(3))
    w.swap.runner = runner
    return runner


def _spend(conn, run_id, input_tokens):
    """记一笔这一遍的输入字数，像没接预算的后台调用那样：只有字数，cost 和 currency 都是空的。
    测试里的单价是每字 1（fallback_price 设成每百万字 1,000,000），所以字数就是花费。"""
    conn.execute("INSERT INTO model_calls (job, template_version, slot, provider, model, input_tokens,"
                 " output_tokens, ok, cause, at, task_id, cost, currency, estimated)"
                 " VALUES (?, 'test', 'work', 'p', 'm', ?, 0, 1, NULL, ?, NULL, NULL, NULL, 0)",
                 (f"exam:{run_id}", input_tokens, now_iso()))


async def _approve(w):
    """你点"跑"：答掉估计卡，等起的后台基线做完。"""
    (card,) = [c for c in w.cards.open_cards() if c.kind == CARD_KIND]
    await w.cards.answer(card.id, "run", via="client")
    await _quiet()


def _marked(conn, name):
    return conn.execute("SELECT 1 FROM migration_tasks WHERE name=?", (name,)).fetchone() is not None


def _email_mid(conn, seq=None):
    if seq is None:
        return conn.execute("SELECT message_id FROM exam_items WHERE kind='email' AND status='active' "
                            "ORDER BY rowid LIMIT 1").fetchone()[0]
    return conn.execute("SELECT message_id FROM mail_messages WHERE seq=?", (seq,)).fetchone()[0]


def _money(amount, currency):
    return t("cost.money", amount=fmt_number(amount, decimals=2), currency=currency)


async def test_estimate_over_limit_asks_once_then_run_starts_baseline(conn, settings, materials, redactor):
    w = await world(conn, settings, materials, redactor, budget={"amount": 1, "currency": "CNY"})
    assert await w.swap.swap() == 20
    assert w.runner.runs == []                                   # 你还没说"跑"，一次都不跑
    (card,) = [c for c in w.cards.open_cards() if c.kind == CARD_KIND]
    assert await w.swap.swap() == 0                              # 卡还开着，不再出第二张
    assert len([c for c in w.cards.open_cards() if c.kind == CARD_KIND]) == 1
    await w.cards.answer(card.id, "run", via="client")
    await _until(lambda: _marked(conn, BASELINE_MARK))
    assert w.runner.runs == [(LABEL, "baseline_sent")] * 2
    assert await w.swap.swap() == 0 and len(w.runner.runs) == 2  # 基线齐了，之后不再问也不再跑
    assert [c for c in w.cards.open_cards() if c.kind == CARD_KIND] == []


async def test_estimate_skip_marks_baseline_done_without_running(conn, settings, materials, redactor):
    w = await world(conn, settings, materials, redactor, budget={"amount": 1, "currency": "CNY"})
    assert await w.swap.swap() == 20
    (card,) = [c for c in w.cards.open_cards() if c.kind == CARD_KIND]
    await w.cards.answer(card.id, "skip", via="client")
    assert _marked(conn, BASELINE_MARK) and w.runner.runs == []
    assert await w.swap.swap() == 0 and w.runner.runs == []
    assert [c for c in w.cards.open_cards() if c.kind == CARD_KIND] == []


async def test_estimate_under_the_cap_still_asks_first(conn, settings, materials, redactor):
    """花费远低于每月上限也先问：卡片对有没有上限、花多花少都一样。"""
    w = await world(conn, settings, materials, redactor, budget={"amount": 1_000_000, "currency": "CNY"})
    assert await w.swap.swap() == 20
    assert w.runner.runs == []
    assert len([c for c in w.cards.open_cards() if c.kind == CARD_KIND]) == 1
    await _approve(w)
    assert w.runner.runs == [(LABEL, "baseline_sent")] * 2
    assert [c for c in w.cards.open_cards() if c.kind == CARD_KIND] == []


async def test_no_cap_asks_before_any_model_call(conn, settings, materials, redactor, memory, history):
    """没有每月上限（默认）：也先出"跑/不跑"卡，你点"跑"之前一次模型调用都没有（真的后台调用也数过）。"""
    w = await world(conn, settings, materials, redactor)
    bg = _Bg()
    _real_runner(w, conn, settings, materials, memory, history, bg)
    assert await w.swap.swap() == 20
    assert (bg.writes, bg.scores) == (0, 0)
    (card,) = [c for c in w.cards.open_cards() if c.kind == CARD_KIND]
    assert card.prompt["text_key"] == "eval.estimate_twice"
    assert await w.swap.swap() == 0 and (bg.writes, bg.scores) == (0, 0)
    await _approve(w)
    assert bg.writes == 40 and _marked(conn, BASELINE_MARK)


async def test_card_says_two_runs_and_the_amount_covers_both_passes(conn, settings, materials, redactor):
    w = await world(conn, settings, materials, redactor)
    await w.swap.swap()
    (card,) = [c for c in w.cards.open_cards() if c.kind == CARD_KIND]
    per_pass, currency = w.swap._pass_estimate()
    assert card.prompt == {"text_key": "eval.estimate_twice",
                           "params": {"cost": _money(2 * per_pass, currency)}}


async def test_estimate_counts_the_write_prompt_not_only_the_reference(conn, settings, materials, redactor):
    """参考正文是空的，写稿提示（模板、题目、层一摘要、记忆）还是要花钱，估计里要有这一部分。"""
    settings.set("budget.fallback_price", {"input_per_mtok": 1_000_000, "output_per_mtok": 0.000001})
    w = await world(conn, settings, materials, redactor)
    assert await w.swap.swap() == 20
    conn.execute("UPDATE exam_items SET reference=''")
    per_pass, _ = w.swap._pass_estimate()
    assert per_pass > 0


async def test_spend_over_one_and_a_half_times_the_estimate_pauses_and_asks(conn, settings, materials, redactor,
                                                                            memory, history):
    settings.set("budget.fallback_price", {"input_per_mtok": 1_000_000, "output_per_mtok": 0.000001})
    w = await world(conn, settings, materials, redactor)
    bg = _Bg()
    runner = _real_runner(w, conn, settings, materials, memory, history, bg)
    assert await w.swap.swap() == 20
    total, _ = w.swap._estimate()
    rid = runner._new_run(runner.label(), "baseline_sent")         # 上一次断在这一遍，花费已经记下了
    _spend(conn, rid, int(total * COST_GUARD) + 1)                # 实际花费超过估计的 1.5 倍
    await _approve(w)
    assert (bg.writes, bg.scores) == (0, 0)                        # 第一次派发前就停了
    (pause,) = [c for c in w.cards.open_cards() if c.kind == PAUSE_KIND]
    assert pause.data == {"reason": "overrun"}
    assert not _marked(conn, BASELINE_MARK)
    await w.cards.answer(pause.id, "run", via="client")            # 你说接着跑
    await _quiet()
    assert _marked(conn, BASELINE_MARK) and bg.writes == 40        # 两遍各 20 题，每题只写一次


async def test_spend_within_one_and_a_half_times_the_estimate_runs_on(conn, settings, materials, redactor,
                                                                      memory, history):
    settings.set("budget.fallback_price", {"input_per_mtok": 1_000_000, "output_per_mtok": 0.000001})
    w = await world(conn, settings, materials, redactor)
    bg = _Bg()
    runner = _real_runner(w, conn, settings, materials, memory, history, bg)
    assert await w.swap.swap() == 20
    total, _ = w.swap._estimate()
    rid = runner._new_run(runner.label(), "baseline_sent")
    _spend(conn, rid, int(total * 1.2))                            # 还在 1.5 倍以内
    await _approve(w)
    assert [c for c in w.cards.open_cards() if c.kind == PAUSE_KIND] == []
    assert _marked(conn, BASELINE_MARK) and bg.writes == 40


async def test_failing_pass_resumes_answered_items_and_stops_after_the_limit(conn, settings, materials, redactor,
                                                                             memory, history):
    """第 6 题判分起一直断网：不从第 1 题重来，答过的题不再发；每次同步只试一次；试满上限就停，等你点"再试"。"""
    w = await world(conn, settings, materials, redactor)
    bg = _Bg(ok_scores=5)
    _real_runner(w, conn, settings, materials, memory, history, bg)
    assert await w.swap.swap() == 20
    await _approve(w)
    assert (bg.writes, bg.scores) == (6, 6)                        # 前 5 题写完、记完分；第 6 题写完，判分断网
    for attempt in range(2, EXAM_BASELINE_MAX_ATTEMPTS + 1):
        assert await w.swap.swap() == 0
        assert (bg.writes, bg.scores) == (6, 5 + attempt)          # 第 1–6 题不再写；第 6 题只重判分
    (pause,) = [c for c in w.cards.open_cards() if c.kind == PAUSE_KIND]
    assert pause.data == {"reason": "failed"}
    for _ in range(3):
        await w.swap.swap()                                        # 停了以后，同步不再派发
    assert (bg.writes, bg.scores) == (6, 5 + EXAM_BASELINE_MAX_ATTEMPTS)
    bg.ok_scores = 10**9
    await w.cards.answer(pause.id, "run", via="client")            # 你点"再试"：次数重新算
    await _quiet()
    assert _marked(conn, BASELINE_MARK)
    assert bg.writes == 40 and bg.scores == 43                     # 第 6 题的稿子只写了一次


async def test_skip_on_the_stop_card_ends_the_baseline_without_more_calls(conn, settings, materials, redactor,
                                                                              memory, history):
    """失败到上限、停下来的卡上点"不跑"：基线记为完成，以后的同步不再派发。"""
    w = await world(conn, settings, materials, redactor)
    bg = _Bg(ok_scores=0)
    _real_runner(w, conn, settings, materials, memory, history, bg)
    assert await w.swap.swap() == 20
    await _approve(w)
    for _ in range(EXAM_BASELINE_MAX_ATTEMPTS - 1):
        await w.swap.swap()
    (pause,) = [c for c in w.cards.open_cards() if c.kind == PAUSE_KIND]
    await w.cards.answer(pause.id, "skip", via="client")
    calls = (bg.writes, bg.scores)
    assert _marked(conn, BASELINE_MARK)
    assert await w.swap.swap() == 0 and (bg.writes, bg.scores) == calls


async def test_paused_model_is_not_a_failed_attempt(conn, settings, materials, redactor, memory, history):
    """系统暂停（不是模型出错）时，同步照常来，但不算失败、不出停止卡；暂停解除以后接着做完。"""
    w = await world(conn, settings, materials, redactor)
    bg = _Bg(fail=lambda: ModelUnavailable(cause="paused", text_key="task.paused.all", params={}))
    _real_runner(w, conn, settings, materials, memory, history, bg)
    bg.down = True
    assert await w.swap.swap() == 20
    await _approve(w)
    for _ in range(EXAM_BASELINE_MAX_ATTEMPTS + 2):
        await w.swap.swap()
    assert [c for c in w.cards.open_cards() if c.kind == PAUSE_KIND] == []
    assert (bg.writes, bg.scores) == (0, 0)
    bg.down = False
    await w.swap.swap()                                            # 暂停解除：下一次同步就接着做完
    assert _marked(conn, BASELINE_MARK) and bg.writes == 40


async def test_body_just_under_the_limit_is_not_a_candidate(conn, settings, materials, redactor):
    short = _sent_exact(EXAM_SENT_MIN_BODY_CHARS - 1)
    w = await world(conn, settings, materials, redactor, sent=short)
    assert await w.swap.swap() == 0
    assert conn.execute("SELECT count(*) FROM exam_items").fetchone()[0] == 0


async def test_body_at_the_limit_is_a_candidate(conn, settings, materials, redactor):
    at_limit = _sent_exact(EXAM_SENT_MIN_BODY_CHARS)
    w = await world(conn, settings, materials, redactor, sent=at_limit)
    assert await w.swap.swap() == 20


def test_body_limit_lives_in_limits_and_the_class_name_is_an_alias():
    assert SentSwap.MIN_BODY_CHARS == EXAM_SENT_MIN_BODY_CHARS


async def test_candidates_are_my_mail_on_the_server_sent_before_first_import(conn, settings, materials, redactor):
    w = await world(conn, settings, materials, redactor)
    conn.execute("INSERT INTO import_runs (id, state, inventory, created_at, updated_at)"
                 " VALUES ('im_1', 'done', '{}', '2025-11-04T00:00:00.000Z', '2025-11-04T00:00:00.000Z')")
    conn.execute("UPDATE mail_messages SET from_addr='other@x.com' WHERE seq=1")          # 不是我发的
    conn.execute("UPDATE mail_messages SET gone=1 WHERE seq=2")                          # 服务器上已经没了
    conn.execute("UPDATE mail_messages SET message_id=NULL WHERE seq=3")                 # 认不出是哪一封
    conn.execute("UPDATE mail_messages SET sent_at='2025-11-05T00:00:00.000Z' WHERE seq=5")  # 导入以后发的
    taken = _email_mid(conn, seq=6)
    w.exam.add_sent_item(drawer="personal", message_id=taken, lang="zh", group_key="g", prompt={},
                         reference="r", source_date="d")                                 # 已经是考题
    seqs = {row["seq"] for row in w.swap.candidates()}
    assert seqs == {4, *range(7, 26)}


async def test_refill_with_nothing_left_records_no_replacement_once(conn, settings, materials, redactor):
    w = await world(conn, settings, materials, redactor)
    assert await w.swap.swap() == 20
    old = conn.execute("SELECT id FROM exam_items WHERE message_id=?", (_email_mid(conn),)).fetchone()[0]
    w.exam.guard_message_id(_email_mid(conn))
    conn.execute("UPDATE mail_messages SET gone=1")                                       # 服务器上再也没有可补的
    assert await w.swap.refill_pending() == 0
    assert await w.swap.refill_pending() == 0
    kinds = [k for (item, k, _) in w.exam.events() if item == old]
    assert kinds.count("no_replacement") == 1 and "replace_pending" in kinds
    assert conn.execute("SELECT 1 FROM exam_items WHERE replaces=?", (old,)).fetchone() is None


async def test_refill_postponed_on_network_error_then_done_next_time(conn, settings, materials, redactor):
    w = await world(conn, settings, materials, redactor)
    assert await w.swap.swap() == 20
    old = conn.execute("SELECT id FROM exam_items WHERE message_id=?", (_email_mid(conn),)).fetchone()[0]
    w.exam.guard_message_id(_email_mid(conn))
    real = w.swap.replace_one
    async def offline(item):
        raise OSError("断网")
    w.swap.replace_one = offline
    assert await w.swap.refill_pending() == 0
    assert "no_replacement" not in [k for (item, k, _) in w.exam.events() if item == old]
    w.swap.replace_one = real
    assert await w.swap.refill_pending() == 1
    new = conn.execute("SELECT kind, detail FROM exam_events WHERE item_id=(SELECT id FROM exam_items"
                       " WHERE replaces=?)", (old,)).fetchone()
    assert new == ("replaced", old)


async def test_mailbox_rebuilt_so_uids_mean_other_mail_is_never_used(conn, settings, materials, redactor):
    w = await world(conn, settings, materials, redactor)
    w.box.folders["Sent"]["uidvalidity"] = 2                                # 服务器重建了邮箱
    assert await w.swap.swap() == 0
    assert conn.execute("SELECT count(*) FROM exam_items").fetchone()[0] == 0


async def test_message_id_that_differs_from_the_cache_is_never_used(conn, settings, materials, redactor):
    w = await world(conn, settings, materials, redactor)
    w.box.folders["Sent"]["msgs"] = {uid: raw_mail(f"other{uid}@x.com", "主题", BODY, frm="alex@example.org",
                                                   to="p@d.com", date="Tue, 03 Nov 2025 09:00:00 +0000")
                                     for uid in w.box.folders["Sent"]["msgs"]}
    assert await w.swap.swap() == 0
    assert conn.execute("SELECT count(*) FROM exam_items").fetchone()[0] == 0


async def test_reply_keeps_the_original_and_secrets_are_redacted(conn, settings, materials, redactor):
    inbox = {1: raw_mail("q1@x.com", "原件主题", "对方原文：请给个说法。" * 3, frm="wang@x.com", to="alex@example.org",
                         date="Tue, 03 Nov 2025 08:00:00 +0000")}
    sent = {i: _reply(f"s{i}@qq.com", f"回复{i}", BODY + f"{i} sk-abcdefghijklmnopqrstuvwx1234", "q1@x.com",
                      "alex@example.org", f"wang@x.com") for i in range(1, 26)}
    w = await world(conn, settings, materials, redactor, sent=sent, inbox=inbox)
    assert await w.swap.swap() == 20
    rows = conn.execute("SELECT prompt, reference FROM exam_items WHERE kind='email'").fetchall()
    assert len(rows) == 20
    for prompt_json, reference in rows:
        prompt = json.loads(prompt_json)
        assert prompt["context"].startswith("原件主题\n对方原文")
        assert "sk-abcdefghijklmnopqrstuvwx1234" not in reference and "[已脱敏:openai]" in reference


async def test_reading_a_voided_exam_item_schedules_refill_in_background(conn, settings):
    class Swap:
        def __init__(self):
            self.calls = 0
        async def refill_pending(self):
            self.calls += 1
            return 0
    tools = MailTools(conn, settings, sync=None, index=None, ledger=None, exam=None, paths=None, redactor=None)
    tools._refill_after_void([])                    # 没有作废：什么也不做
    tools.swap = Swap()
    tools._refill_after_void(["ex_1"])
    await _until(lambda: tools.swap.calls == 1)
    tools.swap = None
    tools._refill_after_void(["ex_2"])              # 没有换题对象：不做，也不报错


async def test_refresh_runs_one_background_task_at_a_time(conn, settings):
    sync = MailSync(conn, settings, FakeKeychain(), MailIndex(conn))
    class Swap:
        def __init__(self):
            self.swaps = self.refills = 0
        async def swap(self):
            self.swaps += 1
            await asyncio.sleep(0.02)
            return 0
        async def refill_pending(self):
            self.refills += 1
            return 0
    sync.swap = Swap()
    await sync._refresh_exam()
    await sync._refresh_exam()                      # 上一个换题还没做完：这一圈不再起换题，补题照做
    assert sync.swap.refills == 2
    await _until(lambda: sync._exam_task.done())
    assert sync.swap.swaps == 1
    await sync._refresh_exam()
    await _until(lambda: sync._exam_task.done())
    assert (sync.swap.swaps, sync.swap.refills) == (2, 3)


async def test_baseline_purpose_is_written_to_exam_runs(conn, settings, materials, memory, history, redactor):
    notifier = Notifier(conn, lambda: [], _push, redactor=redactor)
    cards = CardService(conn, notifier, _push)
    recall = Recall(conn, memory, HistorySearch(conn), materials, history)
    run = ExamRunner(conn, ExamBank(conn, materials), FakeBg(), recall, memory, materials, settings, cards,
                     notifier, rng=random.Random(1))
    baseline = await run.run("stage1-1|x", purpose="baseline_sent")
    manual = await run.run("stage1-1|x")
    purposes = dict(conn.execute("SELECT id, purpose FROM exam_runs").fetchall())
    assert purposes == {baseline: "baseline_sent", manual: "manual"}
