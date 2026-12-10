from megent.memory.store import RecordStatus
from megent.search.fts import FtsTable
from megent.search.tokenize import build_match

def _hits(conn, q):
    return [r for r, _ in FtsTable(conn, "memory_fts", ("body", "terms")).search(build_match([q]), 10)]

def test_index_once_and_idempotent(memory, index, draft_of, conn):
    index.run_once()                       # 清掉夹具 history.append 留下的待办（Task 5 起 append 也入队）
    r = memory.create("r1", draft_of())
    assert index.run_once() == 1
    assert index.run_once() == 0
    seq = memory.get(r.record_id).seq
    assert _hits(conn, "周报") == [seq]

def test_terms_column_finds_other_language(memory, index, draft_of, conn):
    r = memory.create("r1", draft_of(terms=("weekly report",)))
    index.run_once()
    assert _hits(conn, "reports") == [memory.get(r.record_id).seq]

def test_status_change_removes_from_index(memory, index, draft_of, conn):
    r = memory.create("r1", draft_of()); index.run_once()
    memory.set_status("r2", r.record_id, 1, RecordStatus.SUPERSEDED, "x"); index.run_once()
    assert _hits(conn, "周报") == []

def test_rebuild_all(memory, index, draft_of, conn):
    r = memory.create("r1", draft_of()); index.run_once()
    conn.execute("DELETE FROM memory_fts")
    index.rebuild_all()
    assert _hits(conn, "周报") == [memory.get(r.record_id).seq]
