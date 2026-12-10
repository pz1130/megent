# tests/test_backup.py
import json, sqlite3
import pytest
from megent.backup import SNAPSHOT_KEEP, ServiceRunning, Snapshots, finish_quarantine, restore
from megent.db import connect, migrate
from megent.history.store import HistoryStore
from megent.materials.store import MaterialStore
from megent.memory.asklist import AskList
from megent.memory.forget import ForgetList, Forgetter
from megent.memory.index import IndexWorker
from megent.memory.store import MemoryStore, RecordStatus
from megent.secrets.redact import Redactor
from megent.settings import Settings
from tests.fakes import FakeClock

def factories(home):
    def mk_forgetter(c):
        r = Redactor()
        return Forgetter(c, MemoryStore(c), HistoryStore(c, r), MaterialStore(c, r), home,
                         ForgetList(home.forget_list_file), AskList(c))
    return mk_forgetter, lambda c: IndexWorker(c)

def test_take_and_prune_keeps_seven(home, conn):
    clock = FakeClock(1_800_000_000.0)
    snaps = Snapshots(home, conn, clock)
    for _ in range(9):
        snaps.take(); clock.advance(86400)
    infos = snaps.list()
    assert len(infos) == SNAPSHOT_KEEP and infos[0].taken_at > infos[-1].taken_at
    meta = json.loads(infos[0].path.with_suffix(".json").read_text())
    assert meta["schema"] >= 14 and "memory_records" in meta
    assert len(list(home.snapshots_dir.glob("*.db"))) == SNAPSHOT_KEEP

def test_due_after_24h(home, conn):
    clock = FakeClock(1_800_000_000.0)
    snaps = Snapshots(home, conn, clock)
    assert snaps.due()
    snaps.take(); clock.advance(3600)
    assert not snaps.due()
    clock.advance(86400)
    assert snaps.due()

def test_restore_from_older_snapshot_reapplies_forget_list(home, conn, draft_of):
    mem = MemoryStore(conn)
    rid = mem.create("r1", draft_of(content="周报交给王总")).record_id
    IndexWorker(conn).run_once()
    snap = Snapshots(home, conn).take()
    mk_f, mk_i = factories(home)
    mk_f(conn).forget(rid, with_source=False, via="client")
    conn.close()
    rep = restore(home, snap.path, mk_f, mk_i)
    c2 = connect(home.db); migrate(c2)
    assert MemoryStore(c2).get(rid).status is RecordStatus.DELETED and rep.reapplied >= 1
    assert c2.execute("SELECT count(*) FROM memory_fts WHERE memory_fts MATCH '\"王总\"'").fetchone()[0] == 0
    assert Settings(c2).get("system.quarantine") is False
    assert rep.before_copy.exists()
    c2.close()

def test_restore_refuses_while_running(home, conn):
    from megent.control.service import InstanceLock
    snap = Snapshots(home, conn).take()
    lock = InstanceLock(home.lock_file); assert lock.acquire()
    try:
        with pytest.raises(ServiceRunning):
            restore(home, snap.path, *factories(home))
    finally:
        lock.release()

def test_restore_redoes_shared_source_consequences(home, conn, draft_of, user_src):
    from megent.memory.store import RecordStatus
    mem = MemoryStore(conn)
    eid, make = user_src
    a = mem.create("r1", draft_of(content="A")).record_id                  # A、B 共用 eid 这条消息
    b = mem.create("r2", draft_of(content="B")).record_id
    snap = Snapshots(home, conn).take()
    mk_f, mk_i = factories(home)
    mk_f(conn).forget(a, with_source=True, via="client")
    assert mem.get(b).status is RecordStatus.DISABLED
    conn.close()
    restore(home, snap.path, mk_f, mk_i)
    c2 = connect(home.db); migrate(c2)
    m2 = MemoryStore(c2)
    assert m2.get(a).status is RecordStatus.DELETED
    assert m2.get(b).status is RecordStatus.DISABLED and m2.get(b).sources == ()
    assert c2.execute("SELECT deleted FROM entries WHERE id=?", (eid,)).fetchone()[0] == 1
    assert c2.execute("SELECT kind, ref FROM extraction_jobs").fetchall() == [("rebuild", b)]
    c2.close()

def test_restore_then_new_version_still_blocked(home, conn, draft_of):
    from megent.materials.store import Segment
    from megent.memory.store import SourceRef, SourceRole
    ms = MaterialStore(conn, Redactor())
    def add(c_ms, fp, text):
        return c_ms.add(rel_path="工作/回复.docx", source_no=1, drawer="work", author_class="user", kind="docx",
                        fingerprint=fp, size=1, meta={}, segments=[Segment("p1", "body", text, "user")])
    r = add(ms, "f1", "审计回复不写 We agree。")
    ch = ms.chunks(r.material_id)[0]
    src = SourceRef(kind="material", role=SourceRole.USER_MATERIAL, char_start=0, char_end=16,
                    material_id=r.material_id, chunk_id=ch.id, chunk_loc=ch.loc, fingerprint="f1")
    rid = MemoryStore(conn).create("r1", draft_of(sources=(src,), quotes=("审计回复不写 We agree。",))).record_id
    snap = Snapshots(home, conn).take()                      # 快照里：材料还在，没有标记
    mk_f, mk_i = factories(home)
    mk_f(conn).forget(rid, with_source=True, via="client")
    conn.close()
    restore(home, snap.path, mk_f, mk_i)
    c2 = connect(home.db); migrate(c2)
    ms2 = MaterialStore(c2, Redactor())
    assert ms2.get(r.material_id).status == "deleted"
    v2 = add(ms2, "f2", "审计回复不写\nWe agree。")             # 恢复以后，再导入只改了排版的新版本
    assert not v2.paused
    assert c2.execute("SELECT count(*) FROM no_relearn WHERE fingerprint='f2'").fetchone()[0] == 1
    c2.close()

def test_interrupted_restore_finishes_on_start(home, conn):
    s = Settings(conn)
    s.set("system.quarantine", True)
    mk_f, mk_i = factories(home)
    assert finish_quarantine(conn, mk_f(conn), mk_i(conn), s) is True
    assert s.get("system.quarantine") is False
    assert finish_quarantine(conn, mk_f(conn), mk_i(conn), s) is False


def test_interruption_after_database_replacement_keeps_quarantine(home, conn, draft_of, monkeypatch):
    from megent.cli import restore_factories
    from megent.exam.holdout import ExamBank

    rid = MemoryStore(conn).create("save", draft_of()).record_id
    exam = ExamBank(conn, MaterialStore(conn, Redactor()))
    iid = exam.add_question("known", "work", "known:speaking", {"question": "sample"}, "sample", [rid])
    snapshot = Snapshots(home, conn).take()
    make_forgetter, make_index = restore_factories(home)
    make_forgetter(conn).forget(rid, with_source=False, via="client")
    conn.close()

    def interrupt(logger, event, **fields):
        if event == "restore.replaced":
            raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr("megent.backup.log_event", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            restore(home, snapshot.path, make_forgetter, make_index)
    restored = connect(home.db)
    try:
        settings = Settings(restored)
        assert settings.get("system.quarantine") is True
        assert finish_quarantine(restored, make_forgetter(restored), make_index(restored), settings)
        assert MemoryStore(restored).get(rid).status is RecordStatus.DELETED
        assert restored.execute("SELECT status, reference FROM exam_items WHERE id=?", (iid,)).fetchone() == ("void", "")
    finally:
        restored.close()
