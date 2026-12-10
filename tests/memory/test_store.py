import pytest
from megent.memory.store import (Draft, RecordStatus, RecordType, VersionConflict, QUOTE_MAX, SourceRef,
                                 SourceRole)

def test_create_and_get(memory, draft_of, conn):
    r = memory.create("req-1", draft_of())
    assert r.created and not r.duplicate_request and r.version == 1 and r.record_id.startswith("m_")
    rec = memory.get(r.record_id)
    assert rec.content == "给王总的周报分点列出，不超过一页" and rec.status is RecordStatus.ACTIVE
    assert rec.sources[0].role is SourceRole.USER and rec.quotes == ("给王总的周报分点列出",)
    assert rec.terms == ("周报", "weekly report")
    assert [e["kind"] for e in memory.events(r.record_id)] == ["created"]
    assert conn.execute("SELECT target, object_id FROM index_jobs WHERE target='memory'").fetchall() \
        == [("memory", r.record_id)]

def test_same_request_twice_writes_once(memory, draft_of, conn):
    a = memory.create("req-1", draft_of())
    b = memory.create("req-1", draft_of(content="别的"))
    assert b.duplicate_request and b.record_id == a.record_id and not b.created
    assert conn.execute("SELECT count(*) FROM memory_records").fetchone()[0] == 1

def test_version_conflict_shows_both_sides(memory, draft_of):
    r = memory.create("req-1", draft_of())
    memory.update("req-2", r.record_id, 1, {"content": "周报分点列出"})
    with pytest.raises(VersionConflict) as e:
        memory.update("req-3", r.record_id, 1, {"content": "周报写成一段"})
    assert (e.value.expected, e.value.actual) == (1, 2)
    assert e.value.current.content == "周报分点列出"
    assert memory.get(r.record_id).content == "周报分点列出"

def test_update_rejects_unknown_keys(memory, draft_of):
    r = memory.create("req-1", draft_of())
    with pytest.raises(ValueError):
        memory.update("req-2", r.record_id, 1, {"id": "m_x"})

def test_quote_truncated_with_flag(memory, draft_of, conn):
    r = memory.create("req-1", draft_of(quotes=("长" * 250,)))
    text, trunc = conn.execute("SELECT text, truncated FROM memory_quotes WHERE record_id=?",
                               (r.record_id,)).fetchone()
    assert len(text) == QUOTE_MAX and trunc == 1

def test_status_and_find(memory, draft_of):
    a = memory.create("r1", draft_of()).record_id
    b = memory.create("r2", draft_of(content="周报一页以内", drawer="personal")).record_id
    c = memory.create("r3", draft_of(content="过期的", valid_to="2020-01-01")).record_id
    memory.set_status("r4", b, 1, RecordStatus.SUPERSEDED, "replaced")
    ids = {x.id for x in memory.find(drawers=["work", "both"], today="2026-11-12")}
    assert ids == {a}
    assert memory.get(b).status is RecordStatus.SUPERSEDED and memory.get(c).id == c

def test_add_source_and_citing(memory, draft_of, user_src):
    eid, make = user_src
    r = memory.create("r1", draft_of())
    memory.add_source("r2", r.record_id, 1, make(9, 16), "不超过一页")
    rec = memory.get(r.record_id)
    assert len(rec.sources) == 2 and rec.version == 2
    assert memory.citing_entry(eid) == [r.record_id]

def test_erase_blanks_everything(memory, draft_of, conn):
    r = memory.create("r1", draft_of())
    memory.erase("r2", r.record_id, "forget")
    rec = memory.get(r.record_id)
    assert rec.status is RecordStatus.DELETED and rec.content == "" and rec.terms == () and rec.sources == ()
    assert conn.execute("SELECT count(*) FROM memory_quotes").fetchone()[0] == 0

def test_scan_contains_for_single_char(memory, draft_of):
    a = memory.create("r1", draft_of(content="王总要周报")).record_id
    memory.create("r2", draft_of(content="李总要月报"))
    assert [x.id for x in memory.scan_contains("王", ["work"], [RecordStatus.ACTIVE])] == [a]

def test_on_change_called(conn, draft_of):
    from megent.memory.store import MemoryStore
    calls = []
    m = MemoryStore(conn, on_change=lambda: calls.append(1))
    m.create("r1", draft_of())
    assert calls == [1]
