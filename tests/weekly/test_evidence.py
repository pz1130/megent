import time

from megent.db import transaction
from megent.memory.store import RecordType
from megent.weekly.evidence import Evidence
from tests.weekly.test_tidy_auto import iso


def test_add_is_idempotent_and_drawer_scoped(conn):
    ev = Evidence(conn)
    assert ev.add("personal", "correction", "entry:5", {"said": "不对"})
    assert not ev.add("personal", "correction", "entry:5", {"said": "不对"})
    ev.add("work", "draft_diff", "draft:1", {"ours": "a", "final": "b"})
    assert [e["kind"] for e in ev.open("personal")] == ["correction"]
    assert [e["kind"] for e in ev.open("work")] == ["draft_diff"]


def test_used_evidence_not_reopened(conn):
    ev = Evidence(conn)
    ev.add("personal", "correction", "entry:5", {"said": "不对"})
    conn.execute(
        "INSERT INTO weekly_runs (drawer, week, status, started_at, since_at, until_at) "
        "VALUES ('personal', '2026-W47', 'running', 'x', '2000-01-01T00:00:00Z', '2999-01-01T00:00:00Z')"
    )
    with transaction(conn):
        ev.mark_used_in_txn([e["id"] for e in ev.open("personal")], 1)
    assert ev.open("personal") == []


def test_stale_preference(conn, memory, draft_of):
    old = memory.create(
        "r1",
        draft_of("邮件结尾写 Best regards", type=RecordType.PREFERENCE, drawer="personal", block="speaking", sub_item="speaking.en"),
    ).record_id
    conn.execute("UPDATE memory_records SET created_at=? WHERE id=?", (iso(120), old))
    memory.create(
        "r2",
        draft_of("邮件结尾写 Thanks", type=RecordType.PREFERENCE, drawer="personal", block="speaking", sub_item="speaking.en"),
    )
    assert Evidence(conn).stale_prefs("personal", time.time()) == 1
