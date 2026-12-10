# tests/mail/test_learn.py
import time
import pytest
from megent.mail.index import MailIndex
from megent.mail.learn import DraftsOut, MailLearner, norm_text
from megent.mail.sync import MailSync
from tests.fakes import FakeImap, FakeKeychain, raw_mail

def test_norm_text_keeps_a_bare_dashes_line_as_text():
    assert norm_text("请看附件。\n--\n下周一前给我。") == "请看附件。 -- 下周一前给我。"

def test_norm_text_keeps_a_dash_line_that_has_words_as_text():
    """Only the exact line "-- " ends the letter. "-- 下周一前给我。" is an ordinary line of text."""
    assert norm_text("请周五前完成。\n-- 下周一前给我。\n改成周一。") == "请周五前完成。 -- 下周一前给我。 改成周一。"

def test_norm_text_ignores_quotes_and_signature():
    assert norm_text("好的，周五前给你。\n-- \nAlex\n\n在 2026年11月3日 王总 写道：\n> x") == "好的，周五前给你。"

@pytest.fixture
async def env(conn, settings, redactor):
    settings.set("mail.accounts", [{"name": "qq", "imap_host": "h", "imap_port": 993, "smtp_host": "h",
                                    "smtp_port": 465, "username": "alex@example.org"}])
    box = FakeImap({"INBOX": {"flags": "", "uidvalidity": 1, "msgs": {}},
                    "Sent": {"flags": "\\Sent", "uidvalidity": 1, "msgs": {}},
                    "Drafts": {"flags": "\\Drafts", "uidvalidity": 1, "msgs": {}}})
    sync = MailSync(conn, settings, FakeKeychain({"mail:qq": "c"}), MailIndex(conn), session_factory=lambda: box)
    drafts = DraftsOut(conn, redactor)
    learner = MailLearner(conn, drafts, sync)
    sync.on_sent = learner.on_sent
    return box, sync, drafts, learner, conn

async def test_sent_changed_is_compared(env):
    box, sync, drafts, learner, conn = env
    d = drafts.mail("t1", "personal", "qq", "d1@qq.com", "orig@x", ["wang@b.com"], "Re: 审计意见",
                    "王总您好，我们同意您的意见，会在周五前提交。")
    box.folders["Sent"]["msgs"][1] = raw_mail("new@qq.com", "Re: 审计意见", "王总：周五前提交。",
                                               to="wang@b.com", date=time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime(time.time() + 60)))
    await sync.sync_account("qq")
    row = conn.execute("SELECT status, final_body FROM drafts_out WHERE id=?", (d,)).fetchone()
    assert row == ("compared", "王总：周五前提交。")

async def test_sent_unchanged_supports_only(env):
    box, sync, drafts, learner, conn = env
    d = drafts.mail("t1", "personal", "qq", "d2@qq.com", None, ["a@b.com"], "周报", "本周完成三件事。")
    box.folders["Sent"]["msgs"][1] = raw_mail("d2@qq.com", "周报", "本周完成三件事。\n-- \nAlex", to="a@b.com",
                                               date=time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime(time.time() + 60)))
    await sync.sync_account("qq")
    assert conn.execute("SELECT status, body FROM drafts_out WHERE id=?", (d,)).fetchone() == ("unchanged", "")

async def test_edit_below_a_bare_dashes_line_is_compared(env):
    """A line of two dashes is text, not the signature separator, so an edit under it still counts."""
    box, sync, drafts, learner, conn = env
    d = drafts.mail("t1", "personal", "qq", "d7@qq.com", None, ["a@b.com"], "周报", "请看附件。\n--\n下周一前给我。")
    box.folders["Sent"]["msgs"][1] = raw_mail("d7@qq.com", "周报", "请看附件。\n--\n下周二前给我。", to="a@b.com",
                                               date=time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime(time.time() + 60)))
    await sync.sync_account("qq")
    status, final_body = conn.execute("SELECT status, final_body FROM drafts_out WHERE id=?", (d,)).fetchone()
    assert status == "compared" and "下周二前给我。" in final_body

async def test_edit_below_a_dash_line_with_words_is_compared(env):
    """"-- 下周一前给我。" is an ordinary line, not the signature. An edit under it still counts."""
    box, sync, drafts, learner, conn = env
    d = drafts.mail("t1", "personal", "qq", "d10@qq.com", None, ["a@b.com"], "周报", "请周五前完成。\n-- 下周一前给我。\n先这样。")
    box.folders["Sent"]["msgs"][1] = raw_mail("d10@qq.com", "周报", "请周五前完成。\n-- 下周一前给我。\n改成周一。", to="a@b.com",
                                               date=time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime(time.time() + 60)))
    await sync.sync_account("qq")
    status, final_body = conn.execute("SELECT status, final_body FROM drafts_out WHERE id=?", (d,)).fetchone()
    assert status == "compared" and "改成周一。" in final_body

async def test_html_only_reply_is_no_evidence(env):
    """An HTML-only reply flattens to one line, so its quoted history cannot be cut. It is not compared."""
    from email.message import EmailMessage
    box, sync, drafts, learner, conn = env
    d = drafts.mail("t1", "personal", "qq", "d8@qq.com", None, ["a@b.com"], "周报", "本周完成三件事。")
    reply = EmailMessage()
    reply["Message-ID"], reply["Subject"], reply["From"], reply["To"] = "<d8@qq.com>", "周报", "alex@example.org", "a@b.com"
    reply["Date"] = time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime(time.time() + 60))
    reply.set_content("<p>本周完成两件事。</p><blockquote>上一封：本周完成三件事。</blockquote>", subtype="html")
    box.folders["Sent"]["msgs"][1] = reply.as_bytes()
    await sync.sync_account("qq")
    assert conn.execute("SELECT status, body, final_body FROM drafts_out WHERE id=?", (d,)).fetchone() == \
        ("expired", "", None)

async def test_no_final_version_no_evidence(env, monkeypatch):
    box, sync, drafts, learner, conn = env
    d = drafts.mail("t1", "personal", "qq", "d3@qq.com", None, ["a@b.com"], "报价", "x")
    conn.execute("UPDATE drafts_out SET created_at='2000-01-01T00:00:00Z' WHERE id=?", (d,))
    assert learner.expire() == 1
    assert conn.execute("SELECT status, body FROM drafts_out WHERE id=?", (d,)).fetchone() == ("expired", "")

async def test_learning_retried_after_callback_failure_without_new_mail(env):
    box, sync, drafts, learner, conn = env
    d = drafts.mail("t1", "personal", "qq", "d5@qq.com", None, ["a@b.com"], "周报", "本周完成三件事。")
    box.folders["Sent"]["msgs"][1] = raw_mail("d5@qq.com", "周报", "本周完成两件事。", to="a@b.com",
                                               date=time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime(time.time() + 60)))
    real_fetch = box.fetch_raw
    async def fetch_sometimes(uids):
        if box.selected == "Sent" and learner_calls:            # 学习回调取正文时断线
            raise OSError("connection reset")
        return await real_fetch(uids)
    learner_calls = []
    real_scan = learner.scan
    async def scan(account):
        learner_calls.append(account)
        return await real_scan(account)
    learner.scan = scan
    box.fetch_raw = fetch_sometimes
    await sync.sync_account("qq")                                # 邮件进了表，比对没做成
    assert conn.execute("SELECT status FROM drafts_out WHERE id=?", (d,)).fetchone()[0] == "waiting"
    box.fetch_raw = real_fetch
    assert await sync.sync_account("qq") == 0                    # 这一圈没有新邮件
    assert await learner.scan("qq") == 1                         # run_forever 每圈都会调
    assert conn.execute("SELECT status, final_body FROM drafts_out WHERE id=?", (d,)).fetchone() == \
        ("compared", "本周完成两件事。")

async def test_two_draft_versions_sent_latest_unchanged_no_correction(env):
    """模型先存 A、自己改成 B 又存了一版；你直接发 B。B 是"没改"，A 是被取代的旧版——不能生成纠正观察。"""
    box, sync, drafts, learner, conn = env
    a = drafts.mail("t1", "personal", "qq", "da@qq.com", "orig@x", ["wang@b.com"], "Re: 审计意见", "王总您好，我们同意。")
    b = drafts.mail("t1", "personal", "qq", "db@qq.com", "orig@x", ["wang@b.com"], "Re: 审计意见", "王总：同意，周五前提交。")
    later = time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime(time.time() + 60))
    m = raw_mail("db@qq.com", "Re: 审计意见", "王总：同意，周五前提交。", to="wang@b.com", date=later)
    from email import message_from_bytes
    msg = message_from_bytes(m); msg["In-Reply-To"] = "<orig@x>"
    box.folders["Sent"]["msgs"][1] = msg.as_bytes()
    await sync.sync_account("qq")
    rows = dict(conn.execute("SELECT id, status FROM drafts_out"))
    assert rows == {a: "superseded", b: "unchanged"}
    assert conn.execute("SELECT count(*) FROM drafts_out WHERE status='compared'").fetchone()[0] == 0
    assert conn.execute("SELECT body FROM drafts_out WHERE id=?", (a,)).fetchone()[0] == ""

async def test_ambiguous_fuzzy_match_gives_no_evidence(env):
    """两条草稿回同一封信，你另写了一封发出（Message-ID 都对不上）：分不清对应哪条，都不当证据。"""
    box, sync, drafts, learner, conn = env
    a = drafts.mail("t1", "personal", "qq", "da@qq.com", "orig@x", ["wang@b.com"], "Re: 审计意见", "版本一")
    b = drafts.mail("t2", "personal", "qq", "db@qq.com", "orig@x", ["wang@b.com"], "Re: 审计意见", "版本二")
    later = time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime(time.time() + 60))
    from email import message_from_bytes
    msg = message_from_bytes(raw_mail("mine@qq.com", "Re: 审计意见", "我自己写的", to="wang@b.com", date=later))
    msg["In-Reply-To"] = "<orig@x>"
    box.folders["Sent"]["msgs"][1] = msg.as_bytes()
    await sync.sync_account("qq")
    assert dict(conn.execute("SELECT id, status FROM drafts_out")) == {a: "ambiguous", b: "ambiguous"}

async def test_sent_before_draft_or_other_recipient_not_matched(env):
    box, sync, drafts, learner, conn = env
    d = drafts.mail("t1", "personal", "qq", "d4@qq.com", None, ["a@b.com"], "周报", "x")
    box.folders["Sent"]["msgs"][1] = raw_mail("old@qq.com", "周报", "y", to="a@b.com", date="Tue, 03 Nov 2020 09:00:00 +0000")
    box.folders["Sent"]["msgs"][2] = raw_mail("other@qq.com", "周报", "y", to="z@z.com",
                                               date=time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime(time.time() + 60)))
    await sync.sync_account("qq")
    assert conn.execute("SELECT status FROM drafts_out WHERE id=?", (d,)).fetchone()[0] == "waiting"

async def learn_files(fl, followed, new, items):
    """照 Inbox 的做法：落盘那一刻存只读副本，和建新任务同一个事务登记待办，提交后跑待办。
    items: [(你发来时的文件名, 落盘文件名, 来源文件)]。"""
    from megent.db import transaction
    shas = [fl.stash(src, orig) for orig, _, src in items]
    with transaction(fl.conn):
        fl.enqueue(followed, new, [(o, l, sha) for (o, l, _), sha in zip(items, shas)])
    return await fl.run_pending()

async def test_file_sent_back_is_compared(conn, redactor, home):
    from megent.mail.learn import FileLearner
    drafts = DraftsOut(conn, redactor)
    import hashlib
    d = drafts.file("t1", "work", "回复函.docx", hashlib.sha256(b"ours").hexdigest())
    (home.task_dirs("t1").work / "回复函.docx").write_text("ours")
    (home.task_dirs("t2").work / "回复函.docx").write_text("mine")
    from megent.distill.parse import Parsed
    from megent.materials.store import Segment
    async def parse_one(path):
        text = "我们同意贵方意见。" if path.read_text() == "ours" else "收到，周五前回复。"
        return Parsed(kind="docx", meta={}, segments=[Segment(loc="p1", role="body", text=text, author="")],
                      email=None, truncated=False)
    fl = FileLearner(conn, drafts, home, parse_one)
    assert await learn_files(fl, "t1", "t2", [("回复函.docx", "回复函.docx", home.task_dirs("t2").work / "回复函.docx")]) == 1
    assert conn.execute("SELECT status, body, final_body FROM drafts_out WHERE id=?", (d,)).fetchone() == \
        ("compared", "我们同意贵方意见。", "收到，周五前回复。")

async def test_returned_file_renamed_on_copy_still_matches_by_original_name(conn, redactor, home):
    """复制进新任务时和交付文件重名、被改成 "回复函 (2).docx"：按原始名认，读改名后的文件。"""
    import hashlib
    from megent.distill.parse import Parsed
    from megent.mail.learn import FileLearner
    from megent.materials.store import Segment
    drafts = DraftsOut(conn, redactor)
    d = drafts.file("t1", "work", "回复函.docx", hashlib.sha256(b"ours").hexdigest())
    (home.task_dirs("t1").work / "回复函.docx").write_text("ours")
    (home.task_dirs("t2").work / "回复函.docx").write_text("ours")              # 复制过去的交付文件
    (home.task_dirs("t2").work / "回复函 (2).docx").write_text("mine")          # 你发回的那份
    async def parse_one(path):
        text = "我们同意贵方意见。" if path.read_text() == "ours" else "收到，周五前回复。"
        return Parsed(kind="docx", meta={}, segments=[Segment(loc="p1", role="body", text=text, author="")],
                      email=None, truncated=False)
    assert await learn_files(FileLearner(conn, drafts, home, parse_one),
        "t1", "t2", [("回复函.docx", "回复函 (2).docx", home.task_dirs("t2").work / "回复函 (2).docx")]) == 1
    assert conn.execute("SELECT status, final_ref FROM drafts_out WHERE id=?", (d,)).fetchone() == \
        ("compared", "t2:回复函 (2).docx")

async def test_one_returned_file_never_matches_two_drafts(conn, redactor, home):
    """交付了报告和附件两个 .docx，你只发回一个改了名的：不当证据，也不会两条都配上它。"""
    import hashlib
    from megent.mail.learn import FileLearner
    drafts = DraftsOut(conn, redactor)
    a = drafts.file("t1", "work", "报告.docx", hashlib.sha256(b"r").hexdigest())
    b = drafts.file("t1", "work", "附件.docx", hashlib.sha256(b"x").hexdigest())
    (home.task_dirs("t2").work / "报告-改.docx").write_text("mine")
    async def parse_one(path):
        raise AssertionError("有歧义就不该解析")
    assert await learn_files(FileLearner(conn, drafts, home, parse_one),
        "t1", "t2", [("报告-改.docx", "报告-改.docx", home.task_dirs("t2").work / "报告-改.docx")]) == 0
    rows = conn.execute("SELECT status, body FROM drafts_out WHERE id IN (?, ?)", (a, b)).fetchall()
    assert rows == [("ambiguous", ""), ("ambiguous", "")]

async def test_exact_name_claims_file_before_extension_fallback(conn, redactor, home):
    """发回同名的报告：确切匹配认走它；附件没有候选，保持 waiting，不会拿报告去比。"""
    import hashlib
    from megent.distill.parse import Parsed
    from megent.mail.learn import FileLearner
    from megent.materials.store import Segment
    drafts = DraftsOut(conn, redactor)
    a = drafts.file("t1", "work", "报告.docx", hashlib.sha256(b"ours").hexdigest())
    b = drafts.file("t1", "work", "附件.docx", hashlib.sha256(b"att").hexdigest())
    (home.task_dirs("t1").work / "报告.docx").write_text("ours")
    (home.task_dirs("t2").work / "报告 (2).docx").write_text("mine")
    async def parse_one(path):
        text = {"ours": "原稿", "mine": "改稿"}[path.read_text()]
        return Parsed(kind="docx", meta={}, segments=[Segment(loc="p1", role="body", text=text, author="")],
                      email=None, truncated=False)
    assert await learn_files(FileLearner(conn, drafts, home, parse_one),
        "t1", "t2", [("报告.docx", "报告 (2).docx", home.task_dirs("t2").work / "报告 (2).docx")]) == 1
    assert conn.execute("SELECT status FROM drafts_out WHERE id=?", (a,)).fetchone()[0] == "compared"
    assert conn.execute("SELECT status FROM drafts_out WHERE id=?", (b,)).fetchone()[0] == "waiting"

async def test_learning_reads_received_copy_not_file_rewritten_by_new_task(conn, redactor, home):
    """比对还没读到文件，新任务先把它改了：学的仍是你发来的那一版，不是模型的改写。"""
    import hashlib
    from megent.db import transaction
    from megent.distill.parse import Parsed
    from megent.mail.learn import FileLearner
    from megent.materials.store import Segment
    drafts = DraftsOut(conn, redactor)
    d = drafts.file("t1", "work", "回复函.docx", hashlib.sha256(b"ours").hexdigest())
    (home.task_dirs("t1").work / "回复函.docx").write_text("ours")
    src = home.task_dirs("t2").work / "回复函.docx"
    src.write_text("mine")
    async def parse_one(path):
        text = {"ours": "我们同意贵方意见。", "mine": "收到，周五前回复。", "model": "我们完全同意。"}[path.read_text()]
        return Parsed(kind="docx", meta={}, segments=[Segment(loc="p1", role="body", text=text, author="")],
                      email=None, truncated=False)
    fl = FileLearner(conn, drafts, home, parse_one)
    sha = fl.stash(src, "回复函.docx")
    with transaction(conn):
        fl.enqueue("t1", "t2", [("回复函.docx", "回复函.docx", sha)])
    src.write_text("model")                                                   # 新任务先改了工作目录里的文件
    assert await fl.run_pending() == 1
    assert conn.execute("SELECT final_body FROM drafts_out WHERE id=?", (d,)).fetchone()[0] == "收到，周五前回复。"

async def test_pending_comparison_survives_restart_and_parse_failure_once(conn, redactor, home):
    """登记以后进程退出、重启后第一次解析又失败：之后照样补上，而且只出一份证据。"""
    import asyncio
    import hashlib
    from megent.db import transaction
    from megent.distill.parse import Parsed
    from megent.mail.learn import FileLearner
    from megent.materials.store import Segment
    drafts = DraftsOut(conn, redactor)
    d = drafts.file("t1", "work", "回复函.docx", hashlib.sha256(b"ours").hexdigest())
    (home.task_dirs("t1").work / "回复函.docx").write_text("ours")
    src = home.task_dirs("t2").work / "回复函.docx"
    src.write_text("mine")
    async def never(path):
        raise AssertionError("进程在跑待办之前就退出了")
    before = FileLearner(conn, drafts, home, never)
    sha = before.stash(src, "回复函.docx")
    with transaction(conn):
        before.enqueue("t1", "t2", [("回复函.docx", "回复函.docx", sha)])
    # —— 进程退出；重启后换一个 FileLearner ——
    broken = [True]
    parsed: list[str] = []
    async def parse_one(path):
        parsed.append(path.read_text())
        await asyncio.sleep(0)                 # yields: a second run_pending starts while this one is parsing
        if broken[0]:
            raise RuntimeError("解析容器没起来")
        text = "我们同意贵方意见。" if path.read_text() == "ours" else "收到，周五前回复。"
        return Parsed(kind="docx", meta={}, segments=[Segment(loc="p1", role="body", text=text, author="")],
                      email=None, truncated=False)
    fl = FileLearner(conn, drafts, home, parse_one)
    assert await fl.run_pending() == 0
    assert conn.execute("SELECT status, attempts FROM file_returns").fetchone() == ("pending", 1)
    assert conn.execute("SELECT status FROM drafts_out WHERE id=?", (d,)).fetchone()[0] == "waiting"
    broken[0] = False
    parsed.clear()
    assert sorted(await asyncio.gather(fl.run_pending(), fl.run_pending())) == [0, 1]   # 同时两次只跑一次
    assert parsed == ["ours", "mine"]      # one batch ran: each version was parsed exactly once
    assert await fl.run_pending() == 0
    assert conn.execute("SELECT status FROM file_returns").fetchone()[0] == "done"
    assert conn.execute("SELECT count(*) FROM drafts_out WHERE status='compared'").fetchone()[0] == 1

async def test_returned_file_diff_reaches_habit_observer_with_both_versions(conn, redactor, home, history, tasks, settings):
    pytest.importorskip("megent.habits.observe", reason="needs Task 28 (megent.habits); remove this line when it lands")
    import hashlib
    from megent.distill.parse import Parsed
    from megent.drawers import Drawer
    from megent.habits.observe import HabitObserver
    from megent.habits.profile import TaskProfiler
    from megent.history.store import EntryKind as K
    from megent.mail.learn import FileLearner
    from megent.materials.store import Segment
    from tests.fakes import FakeBg
    t = tasks.create(history.new_session("pending"), "回复函", "client", drawer=Drawer.WORK, prompt_version="stage2-1")
    history.append(t.session_id, K.USER_MESSAGE, {"text": "写回复函"}, role="user", channel="client")
    (home.task_dirs(t.id).work / "回复函.docx").write_text("ours")
    (home.task_dirs("t2").work / "回复函.docx").write_text("mine")
    drafts = DraftsOut(conn, redactor)
    drafts.file(t.id, "work", "回复函.docx", hashlib.sha256(b"ours").hexdigest())
    async def parse_one(path):
        text = "我们同意贵方意见。" if path.read_text() == "ours" else "收到，周五前回复。"
        return Parsed(kind="docx", meta={}, segments=[Segment(loc="p1", role="body", text=text, author="")],
                      email=None, truncated=False)
    assert await learn_files(FileLearner(conn, drafts, home, parse_one),
        t.id, "t2", [("回复函.docx", "回复函.docx", home.task_dirs("t2").work / "回复函.docx")]) == 1
    bg = FakeBg([{"task_type": "document", "recipient": None, "purpose": "reply", "language": "zh"},
                 {"observations": [{"aspect": "wording", "observed": "不写同意"}]}])
    await HabitObserver(conn, history, TaskProfiler(conn, history, bg), bg, settings).run_once()
    user = bg.calls[-1]["user"]
    assert "我们同意贵方意见。" in user and "收到，周五前回复。" in user        # 两版都交给了模型
    assert conn.execute("SELECT source FROM habit_observations").fetchone()[0] == "file_diff"


async def test_compared_draft_is_evidence(env):
    from megent.weekly.evidence import Evidence

    box, sync, drafts, learner, conn = env
    learner.evidence = Evidence(conn)
    d = drafts.mail(
        "t1", "personal", "qq", "d1@qq.com", "orig@x", ["wang@b.com"], "Re: 审计意见",
        "王总您好，我们同意您的意见，会在周五前提交。",
    )
    box.folders["Sent"]["msgs"][1] = raw_mail(
        "new@qq.com",
        "Re: 审计意见",
        "王总：周五前提交。",
        to="wang@b.com",
        date=time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime(time.time() + 60)),
    )
    await sync.sync_account("qq")
    rows = conn.execute("SELECT drawer, kind, ref FROM reflect_evidence").fetchall()
    assert ("personal", "draft_diff", f"draft:{d}") in rows

