# tests/harness/test_learning_wiring.py
"""Task 26 wiring: delivery registers drafts, the follow-up paths queue the files you send back, forgetting clears them."""
import asyncio
import hashlib
import json
from pathlib import Path

from megent.control.intake import InboundMessage
from megent.db import transaction
from megent.distill.parse import Parsed
from megent.harness.inbox import Inbox
from megent.materials.store import Segment
from megent.mail.learn import DraftsOut, FileLearner
from megent.memory.forget_stage2 import stage2_drops
from megent.tasks.store import TaskState as S
from tests.harness.test_deliver import env, run_tool  # noqa: F401  (the delivery fixture)
from tests.harness.test_route import live


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def _parse_one(path):
    text = path.read_text()
    return Parsed(kind="docx", meta={}, segments=[Segment(loc="p1", role="body", text=text, author="")],
                  email=None, truncated=False)


async def _settled(conn, draft_id: int) -> tuple:
    """The draft's (status, final_ref, final_body, body) once a background comparison has closed it."""
    for _ in range(300):
        row = conn.execute("SELECT status, final_ref, final_body, body FROM drafts_out WHERE id=?", (draft_id,)).fetchone()
        if row[0] != "waiting":
            return row
        await asyncio.sleep(0.01)
    return row


async def test_delivered_attachment_is_registered_as_a_draft(env, redactor):
    d, calls, t, lease, cfg, other, home, conn = env
    d.drafts_out_file = DraftsOut(conn, redactor).file
    (home.task_dirs(t.id).work / "报告.docx").write_text("x")
    await run_tool(d, lease, cfg, {"unverified": ["初稿"], "files": ["报告.docx"]}, conn)
    assert conn.execute("SELECT kind, task_id, drawer, file_name, fingerprint, body, status FROM drafts_out").fetchall() \
        == [("file", t.id, "personal", "报告.docx", _sha(b"x"), "", "waiting")]


async def test_followup_from_unread_interjection_queues_the_file_you_sent(stack, home, conn, redactor):
    task = await stack.submit("写报告")
    stack.conn.execute("UPDATE tasks SET state='done', delivered_at='x' WHERE id=?", (task.id,))
    old = home.task_dirs(task.id).work
    (old / "报告.docx").write_text("ours")
    stack.conn.execute("INSERT INTO deliveries (task_id, verified, unverified, not_done, files, created_at)"
                       " VALUES (?, '[]', '[]', '[]', ?, 'x')",
                       (task.id, json.dumps([{"path": "报告.docx", "fingerprint": _sha(b"ours")}])))
    (old / "报告-2.docx").write_text("mine")              # landed next to the delivered copy when you sent it
    stack.conn.execute("INSERT INTO task_inbox (task_id, channel, external_id, text, files, orig_files, route, status,"
                       " created_at) VALUES (?, 'feishu', 'm9', '按我改的来', ?, ?, 'reply_to', 'unread', 'x')",
                       (task.id, json.dumps(["报告-2.docx"]), json.dumps(["报告.docx"])))
    drafts = DraftsOut(conn, redactor)
    waiting = drafts.file(task.id, "personal", "报告.docx", _sha(b"ours"))
    inbox = Inbox(stack.conn, stack.tasks, stack.history, stack.notifier, home, wake=stack.wakeup.set)
    inbox.file_learner = FileLearner(conn, drafts, home, _parse_one)
    new_id = await inbox.on_task_finished(task.id)
    assert await _settled(conn, waiting) == ("compared", f"{new_id}:报告 (2).docx", "mine", "ours")
    assert conn.execute("SELECT orig_name, landed_name, new_task, status FROM file_returns").fetchall() \
        == [("报告.docx", "报告 (2).docx", new_id, "done")]


async def test_late_attachment_that_opens_a_followup_is_queued_for_comparison(harness2_inbox, tmp_path, redactor):
    h = harness2_inbox
    old = live(h.tasks, h.history, "回复函")
    h.tasks.transition(old.id, S.DONE, "finished")
    (h.intake.paths.task_dirs(old.id).work / "回复函.docx").write_text("ours")
    drafts = DraftsOut(h.conn, redactor)
    waiting = drafts.file(old.id, "personal", "回复函.docx", _sha(b"ours"))
    h.inbox.file_learner = FileLearner(h.conn, drafts, h.intake.paths, _parse_one)
    attachment = tmp_path / "incoming-client/late-reply" / "回复函.docx"
    attachment.parent.mkdir(parents=True)
    attachment.write_text("mine")
    result = await h.intake.handle(InboundMessage("client", "late-reply", "按我改的来", 123, [attachment],
                                                  page_task=old.id))
    assert result.task_id != old.id
    assert await _settled(h.conn, waiting) == ("compared", f"{result.task_id}:回复函.docx", "mine", "ours")


async def test_forgetting_a_task_conversation_drops_its_drafts_and_returned_copies(stack, home, conn, redactor):
    task = await stack.submit("写报告")
    drafts = DraftsOut(conn, redactor)
    drafts.file(task.id, "personal", "报告.docx", _sha(b"ours"))
    src = home.task_dirs(task.id).work / "报告.docx"
    src.write_text("mine")
    learner = FileLearner(conn, drafts, home, _parse_one)
    sha = learner.stash(src, "报告.docx")
    with transaction(conn):
        learner.enqueue("older", task.id, [("报告.docx", "报告.docx", sha)])
    first_message = conn.execute("SELECT MIN(id) FROM entries WHERE session_id=? AND kind='user_message'",
                                 (task.session_id,)).fetchone()[0]
    entry_drops, _, _ = stage2_drops(conn, home)
    for drop in entry_drops:
        drop([first_message])
    assert conn.execute("SELECT count(*) FROM drafts_out WHERE task_id=?", (task.id,)).fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM file_returns").fetchone()[0] == 0
    assert not (home.returned_root / sha[:2] / sha / "报告.docx").exists()


RETURNED = "收到，周五前回复。"


def _rows_with_text(conn, needle: str) -> list[tuple[str, str]]:
    """(table, column) of every stored value that contains needle. Every table in the database is searched."""
    found = []
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()]
    for table in tables:
        cur = conn.execute(f'SELECT * FROM "{table}"')
        columns = [c[0] for c in cur.description]
        for row in cur.fetchall():
            for column, value in zip(columns, row):
                if isinstance(value, bytes):
                    value = value.decode("utf-8", "replace")
                if isinstance(value, str) and needle in value:
                    found.append((table, column))
    return found


async def _returned_follow_up(stack, home, conn, redactor, parse_one):
    """An old task with a waiting draft, and a follow-up task that carries the file you sent back."""
    old = await stack.submit("写报告")
    new = await stack.submit("接着改")
    drafts = DraftsOut(conn, redactor)
    waiting = drafts.file(old.id, "personal", "报告.docx", _sha(b"ours"))
    (home.task_dirs(old.id).work / "报告.docx").write_text("ours")
    returned = home.task_dirs(new.id).work / "报告.docx"
    returned.write_text(RETURNED)
    learner = FileLearner(conn, drafts, home, parse_one)
    sha = learner.stash(returned, "报告.docx")
    with transaction(conn):
        learner.enqueue(old.id, new.id, [("报告.docx", "报告.docx", sha)])
    return old, new, waiting, learner, sha


def _forget_first_message(conn, home, task) -> None:
    first = conn.execute("SELECT MIN(id) FROM entries WHERE session_id=? AND kind='user_message'",
                         (task.session_id,)).fetchone()[0]
    with transaction(conn):
        for drop in stage2_drops(conn, home)[0]:
            drop([first])


async def test_forgetting_only_the_followup_leaves_no_returned_text_in_the_database(stack, home, conn, redactor):
    old, new, waiting, learner, sha = await _returned_follow_up(stack, home, conn, redactor, _parse_one)
    assert await learner.run_pending() == 1
    assert _rows_with_text(conn, RETURNED) != []                      # stored as the earlier draft's final version
    conn.execute(
        "INSERT INTO habit_observations (drawer, task_id, task_type, aspect, observed, source, source_ref,"
        " template_version, created_at) VALUES ('personal', ?, 'document', 'wording', ?, 'file_diff', ?, 'v', 'x')",
        (old.id, RETURNED, str(waiting)),
    )
    _forget_first_message(conn, home, new)
    assert _rows_with_text(conn, RETURNED) == []
    assert conn.execute("SELECT status, final_ref, final_body FROM drafts_out WHERE id=?", (waiting,)).fetchone() \
        == ("expired", None, None)
    assert not (home.returned_root / sha[:2] / sha / "报告.docx").exists()


async def test_forget_while_the_returned_file_is_read_writes_nothing(stack, home, conn, redactor):
    """The follow-up is forgotten after both versions were read but before the comparison commits."""
    state, reads = {}, []

    async def read_then_forget(path):
        reads.append(path)
        parsed = await _parse_one(path)
        if len(reads) == 2:
            _forget_first_message(conn, home, state["new"])
        return parsed

    old, new, waiting, learner, _ = await _returned_follow_up(stack, home, conn, redactor, read_then_forget)
    state["new"] = new
    assert await learner.run_pending() == 0
    assert _rows_with_text(conn, RETURNED) == []
    assert conn.execute("SELECT status, final_body FROM drafts_out WHERE id=?", (waiting,)).fetchone() \
        == ("waiting", None)


async def test_returned_copy_is_kept_before_the_transaction_opens(harness2_inbox, tmp_path, redactor):
    h = harness2_inbox
    old = live(h.tasks, h.history, "回复函")
    h.tasks.transition(old.id, S.DONE, "finished")
    (h.intake.paths.task_dirs(old.id).work / "回复函.docx").write_text("ours")
    DraftsOut(h.conn, redactor).file(old.id, "personal", "回复函.docx", _sha(b"ours"))
    learner = FileLearner(h.conn, DraftsOut(h.conn, redactor), h.intake.paths, _parse_one)
    inside, keep = [], learner.stash

    def stash_and_note(src, name):
        inside.append(h.conn.in_transaction)
        return keep(src, name)
    learner.stash = stash_and_note
    h.inbox.file_learner = learner
    attachment = tmp_path / "incoming-client/late-reply" / "回复函.docx"
    attachment.parent.mkdir(parents=True)
    attachment.write_text("mine")
    result = await h.intake.handle(InboundMessage("client", "late-reply", "按我改的来", 123, [attachment],
                                                  page_task=old.id))
    assert result.task_id != old.id
    assert inside == [False]           # the copy was made before the routed op's transaction began


async def test_file_changed_after_it_was_kept_is_not_learned(harness2_inbox, tmp_path, redactor):
    h = harness2_inbox
    old = live(h.tasks, h.history, "回复函")
    h.tasks.transition(old.id, S.DONE, "finished")
    (h.intake.paths.task_dirs(old.id).work / "回复函.docx").write_text("ours")
    drafts = DraftsOut(h.conn, redactor)
    waiting = drafts.file(old.id, "personal", "回复函.docx", _sha(b"ours"))
    learner = FileLearner(h.conn, drafts, h.intake.paths, _parse_one)
    keep = learner.stash

    def keep_then_edit(src, name):
        sha = keep(src, name)
        Path(src).write_text("edited after it was kept")
        return sha
    learner.stash = keep_then_edit
    h.inbox.file_learner = learner
    attachment = tmp_path / "incoming-client/late-reply" / "回复函.docx"
    attachment.parent.mkdir(parents=True)
    attachment.write_text("mine")
    result = await h.intake.handle(InboundMessage("client", "late-reply", "按我改的来", 123, [attachment],
                                                  page_task=old.id))
    assert result.task_id != old.id
    assert h.conn.execute("SELECT count(*) FROM file_returns").fetchone()[0] == 0
    assert h.conn.execute("SELECT status FROM drafts_out WHERE id=?", (waiting,)).fetchone()[0] == "waiting"


async def test_inbox_file_changed_after_it_was_kept_is_not_learned(stack, home, conn, redactor):
    task = await stack.submit("写报告")
    stack.conn.execute("UPDATE tasks SET state='done', delivered_at='x' WHERE id=?", (task.id,))
    old = home.task_dirs(task.id).work
    (old / "报告.docx").write_text("ours")
    stack.conn.execute("INSERT INTO deliveries (task_id, verified, unverified, not_done, files, created_at)"
                       " VALUES (?, '[]', '[]', '[]', ?, 'x')",
                       (task.id, json.dumps([{"path": "报告.docx", "fingerprint": _sha(b"ours")}])))
    (old / "报告-2.docx").write_text("mine")
    stack.conn.execute("INSERT INTO task_inbox (task_id, channel, external_id, text, files, orig_files, route, status,"
                       " created_at) VALUES (?, 'feishu', 'm9', '按我改的来', ?, ?, 'reply_to', 'unread', 'x')",
                       (task.id, json.dumps(["报告-2.docx"]), json.dumps(["报告.docx"])))
    waiting = DraftsOut(conn, redactor).file(task.id, "personal", "报告.docx", _sha(b"ours"))
    learner = FileLearner(conn, DraftsOut(conn, redactor), home, _parse_one)
    keep = learner.stash

    def keep_then_edit(src, name):
        sha = keep(src, name)
        Path(src).write_text("edited after it was kept")
        return sha
    learner.stash = keep_then_edit
    inbox = Inbox(stack.conn, stack.tasks, stack.history, stack.notifier, home, wake=stack.wakeup.set)
    inbox.file_learner = learner
    assert await inbox.on_task_finished(task.id) is not None
    assert conn.execute("SELECT count(*) FROM file_returns").fetchone()[0] == 0
    assert conn.execute("SELECT status FROM drafts_out WHERE id=?", (waiting,)).fetchone()[0] == "waiting"
