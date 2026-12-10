import json

import pytest

from megent.cards import CardOption, CardService
from megent.db import transaction
from megent.outbox import Notifier
from megent.weekly.cards import queue_card
from megent.weekly.changes import TidyChanges
from megent.weekly.forget import WeeklyForget


@pytest.fixture
def env(conn):
    async def push(kind, data):
        pass

    notifier = Notifier(conn, lambda: [], push)
    cards = CardService(conn, notifier, push)
    conn.execute(
        "INSERT INTO weekly_runs (drawer, week, status, started_at, since_at, until_at) "
        "VALUES ('personal', '2026-W47', 'done', 'x', '2000-01-01T00:00:00Z', '2999-01-01T00:00:00Z')"
    )
    return WeeklyForget(conn, cards), cards, conn


def test_forgotten_record_leaves_no_copies(env):
    wf, cards, conn = env
    conn.execute(
        "INSERT INTO tidy_changes (run_id, kind, target, before, after, created_at) VALUES (1, 'merge', 'r_keep', ?, ?, 'x')",
        (json.dumps({"other": "r_gone", "content": "旧内容"}), "{}"),
    )
    conn.execute(
        "INSERT INTO reflect_evidence (drawer, kind, ref, detail, created_at) VALUES ('personal', 'correction', 'entry:5', ?, 'x')",
        (json.dumps({"record_id": "r_gone", "said": "旧"}),),
    )
    queue_card(
        conn,
        "personal",
        "reflect",
        "memory_change",
        "fp1",
        1,
        {"record_id": "r_gone", "before": "旧内容", "after": "新", "examples": []},
    )
    with transaction(conn):
        wf.on_record_dropped("r_gone")
    assert conn.execute("SELECT count(*) FROM tidy_changes").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM reflect_evidence").fetchone()[0] == 0
    assert conn.execute("SELECT status, data FROM weekly_cards").fetchone() == ("void", "{}")


async def test_shown_card_is_voided(env):
    wf, cards, conn = env
    cid = await cards.create(
        None,
        "weekly",
        {"text": "旧内容"},
        [CardOption("accept", label="认可")],
        data={"free_text": True, "drawer": "personal"},
    )
    queue_card(
        conn,
        "personal",
        "reflect",
        "memory_change",
        "fp2",
        1,
        {"record_id": "r_gone", "before": "旧内容", "after": "新", "examples": ["entry:7"]},
    )
    conn.execute("UPDATE weekly_cards SET status='shown', card_id=?", (cid,))
    with transaction(conn):
        wf.on_entries_dropped([7])
    assert wf.voided_cards() == [cid] and not cards.is_open(cid)


def test_forgotten_entries_drop_letgo_samples(env, tasks, history):
    wf, cards, conn = env
    from megent.history.store import EntryKind

    t = tasks.create(history.new_session("x"), "给供应商的信", "client")
    eid = history.append(tasks.config(t.id).session_id, EntryKind.USER_MESSAGE, {"text": "原话"}, role="user")
    conn.execute(
        "INSERT INTO letgo (id, drawer, task_type, audience, purpose, language, status, card_id, samples, created_at) "
        "VALUES ('lg_00000001', 'personal', 'email', '供应商', 'request', 'en', 'proposed', NULL, ?, 'x')",
        (json.dumps([{"task_id": t.id, "title": "给供应商的信", "excerpt": "Dear"}]),),
    )
    with transaction(conn):
        wf.on_entries_dropped([eid])
    assert conn.execute("SELECT count(*) FROM letgo").fetchone()[0] == 0


def test_draft_evidence_gone_with_draft(env):
    wf, cards, conn = env
    conn.execute(
        "INSERT INTO reflect_evidence (drawer, kind, ref, detail, created_at) "
        "VALUES ('personal', 'draft_diff', 'draft:999', '{}', 'x')"
    )
    with transaction(conn):
        wf.on_any_drop()
    assert conn.execute("SELECT count(*) FROM reflect_evidence").fetchone()[0] == 0


def test_forget_record_end_to_end(conn, home, memory, history, materials, draft_of, redactor):
    from megent.harness.calls import ToolCallLog
    from megent.memory.asklist import AskList
    from megent.memory.forget import ForgetList, Forgetter
    from megent.notes.store import NoteStore

    conn.execute(
        "INSERT INTO weekly_runs (drawer, week, status, started_at, since_at, until_at) "
        "VALUES ('work', '2026-W47', 'done', 'x', '2000-01-01T00:00:00Z', '2999-01-01T00:00:00Z')"
    )
    rid = memory.create("req-end", draft_of("周报发给王总", drawer="work")).record_id
    notes = NoteStore(conn, redactor, ToolCallLog(conn))
    changes = TidyChanges(conn, memory, notes)
    with transaction(conn):
        changes.record_in_txn(1, "memory_update", rid, {"content": "周报发给王总"}, {"content": "周报发给李总"})
    assert len(changes.for_run(1)) == 1

    f = Forgetter(conn, memory, history, materials, home, ForgetList(home.forget_list_file), AskList(conn))
    wf = WeeklyForget(conn, None)
    f.entry_drops.append(wf.on_entries_dropped)
    f.any_drops.append(wf.on_any_drop)
    f.record_drops.append(wf.on_record_dropped)

    f.forget(rid, with_source=False, via="client")
    assert conn.execute("SELECT count(*) FROM tidy_changes").fetchone()[0] == 0
    assert changes.for_run(1) == []
