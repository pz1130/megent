# tests/mail/test_learn_edges.py
"""Task 26 edge cases that the verbatim tests in test_learn.py do not reach."""
import hashlib
import json
import os
import time

import pytest

from megent.db import transaction
from megent.distill.parse import ParseFailed, Parsed
from megent.harness.limits import FILE_LEARN_MAX_ATTEMPTS, RETURNED_GRACE_S
from megent.mail.index import MailIndex
from megent.mail.learn import DraftsOut, FileLearner, MailLearner
from megent.mail.sync import MailSync
from megent.materials.store import Segment
from tests.fakes import FakeImap, FakeKeychain, raw_mail

LATER = time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime(time.time() + 60))


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _parsed(text: str) -> Parsed:
    return Parsed(kind="docx", meta={}, segments=[Segment(loc="p1", role="body", text=text, author="")],
                  email=None, truncated=False)


async def _parse_content(path):
    return _parsed(path.read_text())


async def _never_parses(path):
    return ParseFailed(error="container down")


async def _silent(account, seqs):
    return 0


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


async def _index_sent_without_learning(sync, learner):
    """Caches the Sent folder with the learner switched off, so a later scan finds the sent mail locally."""
    sync.on_sent = _silent
    await sync.sync_account("qq")
    sync.on_sent = learner.on_sent


async def test_on_sent_without_new_mail_does_not_scan_but_cycle_does(env):
    box, sync, drafts, learner, conn = env
    d = drafts.mail("t1", "personal", "qq", "e1@qq.com", None, ["a@b.com"], "周报", "本周完成三件事。")
    box.folders["Sent"]["msgs"][1] = raw_mail("e1@qq.com", "周报", "本周完成两件事。", to="a@b.com", date=LATER)
    await _index_sent_without_learning(sync, learner)
    assert await learner.on_sent("qq", []) == 0
    assert conn.execute("SELECT status FROM drafts_out WHERE id=?", (d,)).fetchone()[0] == "waiting"
    await learner.cycle()                                  # what MailSync runs once per cycle
    assert conn.execute("SELECT status, final_body FROM drafts_out WHERE id=?", (d,)).fetchone() == \
        ("compared", "本周完成两件事。")


async def test_unreadable_claimed_mail_keeps_its_draft_and_the_older_versions(env):
    box, sync, drafts, learner, conn = env
    older = drafts.mail("t1", "personal", "qq", "old1@qq.com", "orig@x", ["wang@b.com"], "Re: 审计意见", "版本一")
    newer = drafts.mail("t1", "personal", "qq", "new1@qq.com", "orig@x", ["wang@b.com"], "Re: 审计意见", "版本二")
    box.folders["Sent"]["msgs"][1] = raw_mail("new1@qq.com", "Re: 审计意见", "版本二", to="wang@b.com", date=LATER)
    await _index_sent_without_learning(sync, learner)

    async def unreachable(uids):
        raise OSError("connection reset")
    real_fetch = box.fetch_raw
    box.fetch_raw = unreachable
    assert await learner.scan("qq") == 0
    assert dict(conn.execute("SELECT id, status FROM drafts_out")) == {older: "waiting", newer: "waiting"}
    box.fetch_raw = real_fetch
    assert await learner.scan("qq") == 1
    assert dict(conn.execute("SELECT id, status FROM drafts_out")) == {older: "superseded", newer: "unchanged"}


async def test_sent_copy_with_changed_uidvalidity_is_gone_and_gives_no_evidence(env):
    box, sync, drafts, learner, conn = env
    d = drafts.mail("t1", "personal", "qq", "g1@qq.com", None, ["a@b.com"], "周报", "本周完成三件事。")
    box.folders["Sent"]["msgs"][1] = raw_mail("g1@qq.com", "周报", "本周完成两件事。", to="a@b.com", date=LATER)
    await _index_sent_without_learning(sync, learner)
    box.folders["Sent"]["uidvalidity"] = 2                 # the server rebuilt the folder since we indexed it
    assert await learner.scan("qq") == 0
    assert conn.execute("SELECT status FROM drafts_out WHERE id=?", (d,)).fetchone()[0] == "waiting"


async def test_reused_mailbox_name_cannot_learn_from_the_new_account(env, settings):
    box, sync, drafts, learner, conn = env
    await sync.sync_account("qq")
    draft = drafts.mail("t1", "personal", "qq", "old@qq.com", None, ["a@b.com"], "周报", "原稿")
    [original] = settings.get("mail.accounts")
    settings.set("mail.accounts", [{**original, "username": "somebody@qq.com"}])
    box.folders["Sent"]["msgs"][1] = raw_mail("new@qq.com", "周报", "另一账户的正文", frm="somebody@qq.com",
                                              to="a@b.com", date=LATER)
    await sync.sync_account("qq")
    assert conn.execute("SELECT status, body, final_body FROM drafts_out WHERE id=?", (draft,)).fetchone() == \
        ("expired", "", None)


async def test_draft_comparison_respects_the_account_drawer(env, settings):
    box, sync, drafts, learner, conn = env
    [original] = settings.get("mail.accounts")
    settings.set("mail.accounts", [{**original, "drawer": "work"}])
    draft = drafts.mail("t1", "personal", "qq", "moved@qq.com", None, ["a@b.com"], "周报", "个人抽屉的原稿")
    box.folders["Sent"]["msgs"][1] = raw_mail("moved@qq.com", "周报", "工作抽屉的正文", to="a@b.com", date=LATER)
    await sync.sync_account("qq")
    assert conn.execute("SELECT status, final_body FROM drafts_out WHERE id=?", (draft,)).fetchone() == ("waiting", None)


async def test_held_out_mail_cannot_be_used_as_draft_evidence(env, materials):
    from megent.exam.holdout import ExamBank

    box, sync, drafts, learner, conn = env
    draft = drafts.mail("t1", "personal", "qq", "held@qq.com", None, ["a@b.com"], "周报", "原稿")
    ExamBank(conn, materials).add_sent_item(drawer="personal", message_id="held@qq.com", lang="zh",
                                           group_key="sent:b.com:zh", prompt={}, reference="留出正文", source_date=LATER)
    box.folders["Sent"]["msgs"][1] = raw_mail("held@qq.com", "周报", "留出正文", to="a@b.com", date=LATER)
    await sync.sync_account("qq")
    assert conn.execute("SELECT status, final_body FROM drafts_out WHERE id=?", (draft,)).fetchone() == ("waiting", None)


async def test_saving_the_same_draft_twice_is_one_row(conn, redactor):
    drafts = DraftsOut(conn, redactor)
    first = drafts.mail("t1", "personal", "qq", "dup@qq.com", None, ["a@b.com"], "周报", "正文")
    again = drafts.mail("t1", "personal", "qq", "dup@qq.com", None, ["a@b.com"], "周报", "正文")
    assert first == again
    assert conn.execute("SELECT count(*) FROM drafts_out").fetchone()[0] == 1


async def test_compared_without_both_versions_is_refused(conn, redactor):
    drafts = DraftsOut(conn, redactor)
    d = drafts.mail("t1", "personal", "qq", "c1@qq.com", None, ["a@b.com"], "周报", "正文")
    with pytest.raises(ValueError):
        drafts.close(d, "compared", final_ref="1", final_body="")
    assert conn.execute("SELECT status, body FROM drafts_out WHERE id=?", (d,)).fetchone() == ("waiting", "正文")


async def test_expire_covers_file_drafts_too(conn, redactor):
    drafts = DraftsOut(conn, redactor)
    d = drafts.file("t1", "work", "报告.docx", _sha(b"x"))
    conn.execute("UPDATE drafts_out SET created_at='2000-01-01T00:00:00Z' WHERE id=?", (d,))
    learner = MailLearner(conn, drafts, object())
    assert learner.expire() == 1
    assert conn.execute("SELECT status, body FROM drafts_out WHERE id=?", (d,)).fetchone() == ("expired", "")


async def test_returned_copy_that_changed_on_disk_fails_the_batch(conn, redactor, home):
    drafts = DraftsOut(conn, redactor)
    d = drafts.file("t1", "work", "回复函.docx", _sha(b"ours"))
    (home.task_dirs("t1").work / "回复函.docx").write_text("ours")
    src = home.task_dirs("t2").work / "回复函.docx"
    src.write_text("mine")
    learner = FileLearner(conn, drafts, home, _parse_content)
    sha = learner.stash(src, "回复函.docx")
    with transaction(conn):
        learner.enqueue("t1", "t2", [("回复函.docx", "回复函.docx", sha)])
    copy = home.returned_root / sha[:2] / sha / "回复函.docx"
    os.chmod(copy, 0o600)
    copy.write_text("tampered")
    assert await learner.run_pending() == 0
    assert conn.execute("SELECT status FROM file_returns").fetchone()[0] == "failed"
    assert conn.execute("SELECT status FROM drafts_out WHERE id=?", (d,)).fetchone()[0] == "waiting"


async def test_parse_failures_stop_after_the_limit_and_the_draft_waits(conn, redactor, home):
    drafts = DraftsOut(conn, redactor)
    d = drafts.file("t1", "work", "回复函.docx", _sha(b"ours"))
    (home.task_dirs("t1").work / "回复函.docx").write_text("ours")
    src = home.task_dirs("t2").work / "回复函.docx"
    src.write_text("mine")
    learner = FileLearner(conn, drafts, home, _never_parses)
    sha = learner.stash(src, "回复函.docx")
    with transaction(conn):
        learner.enqueue("t1", "t2", [("回复函.docx", "回复函.docx", sha)])
    for _ in range(FILE_LEARN_MAX_ATTEMPTS):
        assert await learner.run_pending() == 0
    assert conn.execute("SELECT status, attempts FROM file_returns").fetchone() == ("failed", FILE_LEARN_MAX_ATTEMPTS)
    assert conn.execute("SELECT status FROM drafts_out WHERE id=?", (d,)).fetchone()[0] == "waiting"


async def test_our_version_is_the_copy_kept_at_delivery_even_after_the_work_file_changed(conn, redactor, home,
                                                                                         tasks, history):
    t1 = tasks.create(history.new_session("pending"), "回复函", "client")       # deliveries rows need a real task
    drafts = DraftsOut(conn, redactor)
    stored = home.delivered_root / t1.id / "1-回复函.docx"
    stored.parent.mkdir(parents=True)
    stored.write_text("ours")
    d = drafts.file(t1.id, "work", "回复函.docx", _sha(b"ours"))
    conn.execute("INSERT INTO deliveries (task_id, verified, unverified, not_done, files, created_at)"
                 " VALUES (?, '[]', '[]', '[]', ?, 'x')",
                 (t1.id, json.dumps([{"path": "回复函.docx", "fingerprint": _sha(b"ours"), "stored": str(stored)}])))
    (home.task_dirs(t1.id).work / "回复函.docx").write_text("overwritten by a later task")
    src = home.task_dirs("t2").work / "回复函.docx"
    src.write_text("mine")
    learner = FileLearner(conn, drafts, home, _parse_content)
    sha = learner.stash(src, "回复函.docx")
    with transaction(conn):
        learner.enqueue(t1.id, "t2", [("回复函.docx", "回复函.docx", sha)])
    assert await learner.run_pending() == 1
    assert conn.execute("SELECT status, body, final_body FROM drafts_out WHERE id=?", (d,)).fetchone() == \
        ("compared", "ours", "mine")


async def test_newest_same_name_draft_claims_the_file_and_older_ones_are_superseded(conn, redactor, home):
    drafts = DraftsOut(conn, redactor)
    old = drafts.file("t1", "work", "回复函.docx", _sha(b"v1"))
    new = drafts.file("t1", "work", "回复函.docx", _sha(b"v2"))
    (home.task_dirs("t1").work / "回复函.docx").write_text("v2")
    src = home.task_dirs("t2").work / "回复函.docx"
    src.write_text("mine")
    learner = FileLearner(conn, drafts, home, _parse_content)
    sha = learner.stash(src, "回复函.docx")
    with transaction(conn):
        learner.enqueue("t1", "t2", [("回复函.docx", "回复函.docx", sha)])
    assert await learner.run_pending() == 1
    assert dict(conn.execute("SELECT id, status FROM drafts_out")) == {old: "superseded", new: "compared"}


async def test_prune_keeps_referenced_copies_and_drops_unreferenced_ones_after_the_grace(conn, redactor, home):
    drafts = DraftsOut(conn, redactor)
    now = time.time()
    learner = FileLearner(conn, drafts, home, _parse_content, clock=lambda: now)
    kept_src = home.task_dirs("t2").work / "a.docx"
    kept_src.write_text("pending one")
    kept = learner.stash(kept_src, "a.docx")
    with transaction(conn):
        learner.enqueue("t1", "t2", [("a.docx", "a.docx", kept)])
    loose_src = home.task_dirs("t2").work / "b.docx"
    loose_src.write_text("nobody refers to me")
    loose = learner.stash(loose_src, "b.docx")
    assert learner.prune_returned() == 0                              # too young to delete
    later = FileLearner(conn, drafts, home, _parse_content, clock=lambda: now + RETURNED_GRACE_S + 1)
    assert later.prune_returned() == 1
    assert (home.returned_root / kept[:2] / kept / "a.docx").exists()
    assert not (home.returned_root / loose[:2] / loose / "b.docx").exists()


async def test_a_reused_copy_survives_a_prune_before_its_batch_is_queued(conn, redactor, home):
    """The same file sent again reuses the copy kept before. Its age starts again, so a prune between the keep
    and the enqueue commit cannot delete it. Otherwise the batch fails its hash check and learns nothing."""
    drafts = DraftsOut(conn, redactor)
    d = drafts.file("t1", "work", "回复函.docx", _sha(b"ours"))
    (home.task_dirs("t1").work / "回复函.docx").write_text("ours")
    src = home.task_dirs("t2").work / "回复函.docx"
    src.write_text("mine")
    learner = FileLearner(conn, drafts, home, _parse_content)
    first = learner.stash(src, "回复函.docx")
    copy = home.returned_root / first[:2] / first / "回复函.docx"
    old = time.time() - RETURNED_GRACE_S - 60
    os.utime(copy, (old, old))                       # kept long ago, and nothing has referred to it since
    sha = learner.stash(src, "回复函.docx")          # the same file is sent again: the kept copy is reused
    assert sha == first
    assert learner.prune_returned() == 0             # the prune that runs before the enqueue commit
    assert copy.exists()
    with transaction(conn):
        learner.enqueue("t1", "t2", [("回复函.docx", "回复函.docx", sha)])
    assert await learner.run_pending() == 1
    assert conn.execute("SELECT status FROM drafts_out WHERE id=?", (d,)).fetchone()[0] == "compared"

async def test_run_forever_calls_the_cycle_hook_after_each_sync(env):
    import asyncio
    box, sync, drafts, learner, conn = env
    cycles = []

    async def on_cycle():
        cycles.append(time.time())
    sync.on_cycle = on_cycle
    loop = asyncio.create_task(sync.run_forever(asyncio.Event()))
    for _ in range(300):
        if cycles:
            break
        await asyncio.sleep(0.01)
    loop.cancel()
    assert cycles


async def test_stash_keeps_a_read_only_copy_and_batches_are_numbered(conn, redactor, home):
    drafts = DraftsOut(conn, redactor)
    learner = FileLearner(conn, drafts, home, _parse_content)
    src = home.task_dirs("t2").work / "回复函.docx"
    src.write_text("mine")
    sha = learner.stash(src, "回复函.docx")
    copy = home.returned_root / sha[:2] / sha / "回复函.docx"
    assert copy.read_text() == "mine" and sha == _sha(b"mine")
    assert oct(copy.stat().st_mode & 0o777) == "0o400"
    assert oct((home.returned_root / sha[:2] / sha).stat().st_mode & 0o777) == "0o700"
    assert learner.stash(src, "回复函.docx") == sha                 # already kept: nothing is written again
    with transaction(conn):
        first = learner.enqueue("t1", "t2", [("回复函.docx", "回复函.docx", sha), ("a.pdf", "a.pdf", sha)])
    with transaction(conn):
        second = learner.enqueue("t1", "t3", [("回复函.docx", "回复函.docx", sha)])
    assert (first, second) == (1, 2)
    assert conn.execute("SELECT batch, count(*) FROM file_returns GROUP BY batch ORDER BY batch").fetchall() == [(1, 2), (2, 1)]
