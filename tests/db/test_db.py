# tests/db/test_db.py
import sqlite3, threading, time
from contextlib import closing
import pytest
from megent.db import connect, migrate, transaction, capabilities, SchemaTooNew, now_iso
from megent.db import migrations as mig_pkg
import importlib.resources as r

def max_migration_number():
    from megent.db import _py_steps
    sql_max = max(int(p.name[:4]) for p in r.files(mig_pkg).iterdir() if p.name.endswith(".sql"))
    return max(sql_max, *_py_steps())

def test_pragmas(home):
    c = connect(home.db)
    assert c.execute("PRAGMA secure_delete").fetchone()[0] == 1
    assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert c.execute("PRAGMA busy_timeout").fetchone()[0] == 5000

def test_migrate_is_idempotent(home):
    c = connect(home.db)
    assert migrate(c) == max_migration_number()
    assert migrate(c) == max_migration_number()
    assert c.execute("PRAGMA user_version").fetchone()[0] == max_migration_number()


def test_stage2_migration_preserves_v38_outbox_and_learning_queue(home, monkeypatch):
    from megent.db import _migration_files

    sql = [(n, body) for n, body in _migration_files() if n <= 38]
    with closing(connect(home.db)) as database:
        with monkeypatch.context() as patch:
            patch.setattr("megent.db._migration_files", lambda: sql)
            patch.setattr("megent.db._py_steps", lambda: {})
            assert migrate(database) == 38
        oid = database.execute(
            "INSERT INTO outgoing(kind,body,created_at) VALUES ('text','{}',?)", (now_iso(),)).lastrowid
        database.execute("INSERT INTO outbox (outgoing_id,channel,status,next_attempt_at,created_at) "
                         "VALUES (?,'feishu','pending',0,?)", (oid, now_iso()))
        database.execute("INSERT INTO drafts_out (task_id,kind,drawer,status,fingerprint,body,created_at) "
                         "VALUES ('task','mail','work','waiting','draft-fingerprint','working draft',?)", (now_iso(),))
        assert migrate(database) == max_migration_number()
        assert database.execute("SELECT status,hold_until FROM outbox").fetchone() == ("pending", None)
        assert database.execute("SELECT schedule_id,push_after FROM outgoing").fetchone() == (None, None)
        assert database.execute("SELECT status,body FROM drafts_out").fetchone() == ("waiting", "working draft")


def test_migration_removes_old_plaintext_feedback(home, monkeypatch):
    from megent.db import _migration_files

    files = _migration_files()
    c = connect(home.db)
    with monkeypatch.context() as patch:
        patch.setattr("megent.db._migration_files", lambda: [(n, sql) for n, sql in files if n <= 20])
        patch.setattr("megent.db._py_steps", lambda: {})
        assert migrate(c) == 20
    c.execute(
        "INSERT INTO routed_ops(channel,external_id,kind,groups,session_id,entry_id,status,created_at) "
        "VALUES('client','old','wrong',?,'s',1,'pending','now')",
        ('{"n":"1.2","rest":"old plaintext feedback"}',))
    assert migrate(c) == max_migration_number()
    assert c.execute("SELECT groups, status FROM routed_ops").fetchone() == ('{"n":"1.2"}', "pending")


@pytest.mark.parametrize("old_version", [7, 14])
def test_migration_queues_existing_task_history_once(home, monkeypatch, redactor, old_version):
    from megent.db import _migration_files
    from megent.history.search import HistorySearch, entry_search_text
    from megent.history.store import HistoryStore
    from megent.memory.index import IndexWorker

    c = connect(home.db)
    old_files = [(number, sql) for number, sql in _migration_files() if number <= old_version]
    with monkeypatch.context() as patch:
        patch.setattr("megent.db._migration_files", lambda: old_files)
        patch.setattr("megent.db._py_steps", lambda: {})
        assert migrate(c) == old_version
    if old_version == 14:
        c.execute("DROP TABLE migration_tasks")
    c.execute("INSERT INTO sessions (id, task_id, created_at) VALUES ('s0','t0','2026-11-11')")
    c.execute("INSERT INTO tasks (id, session_id, title, state, origin_channel, created_at, updated_at) "
              "VALUES ('t0','s0','sample','done','client','2026-11-11','2026-11-11')")
    c.execute("INSERT INTO entries (session_id, kind, content, created_at, role, channel) "
              "VALUES ('s0','user_message','{\"text\":\"migration keyword\"}','2026-11-11','user','client')")
    assert migrate(c) == migrate(c) == max_migration_number()
    history = HistoryStore(c, redactor)
    worker = IndexWorker(c, history_text=lambda eid: entry_search_text(history.get(eid)))
    assert worker.run_once() == 1
    assert len(HistorySearch(c).search(["migration"], "personal")) == 1

def test_refuses_newer_schema(home):
    c = connect(home.db)
    c.execute("PRAGMA user_version=999")
    with pytest.raises(SchemaTooNew):
        migrate(c)

def test_failed_script_rolls_back(home, monkeypatch, tmp_path):
    c = connect(home.db); migrate(c)
    before = c.execute("PRAGMA user_version").fetchone()[0]
    bad = tmp_path / "9998_bad.sql"; bad.write_text("CREATE TABLE ok_t(x); THIS IS NOT SQL;")
    monkeypatch.setattr("megent.db._migration_files", lambda: [(9998, bad.read_text())])
    with pytest.raises(sqlite3.Error):
        migrate(c)
    assert c.execute("PRAGMA user_version").fetchone()[0] == before
    assert c.execute("SELECT name FROM sqlite_master WHERE name='ok_t'").fetchone() is None

def test_transaction_commits_and_rolls_back(conn):
    with transaction(conn):
        conn.execute("INSERT INTO settings VALUES ('a', '1', ?)", (now_iso(),))
    with pytest.raises(RuntimeError):
        with transaction(conn):
            conn.execute("INSERT INTO settings VALUES ('b', '1', ?)", (now_iso(),))
            raise RuntimeError("boom")
    keys = [r[0] for r in conn.execute("SELECT key FROM settings")]
    assert keys == ["a"]

def test_transaction_is_reentrant(conn):
    with pytest.raises(RuntimeError):
        with transaction(conn):
            conn.execute("INSERT INTO settings VALUES ('outer', '1', ?)", (now_iso(),))
            with transaction(conn):
                conn.execute("INSERT INTO settings VALUES ('inner', '1', ?)", (now_iso(),))
            raise RuntimeError("roll back both")
    assert conn.execute("SELECT count(*) FROM settings").fetchone()[0] == 0

def test_capabilities_meet_floor(conn):
    cap = capabilities(conn)
    assert cap.version >= (3, 43, 0) and cap.fts5 and cap.secure_delete

def test_now_iso_format():
    s = now_iso()
    assert len(s) == 24 and s.endswith("Z") and s[10] == "T"

def test_concurrent_writers_wait_instead_of_failing(home):
    migrate(connect(home.db))
    started = threading.Event()
    def hold_lock():
        a = connect(home.db)
        a.execute("BEGIN IMMEDIATE")
        a.execute("INSERT INTO settings VALUES ('x', '1', 't')")
        started.set(); time.sleep(1.0); a.execute("COMMIT"); a.close()
    th = threading.Thread(target=hold_lock); th.start(); started.wait()
    b = connect(home.db)
    t0 = time.monotonic()
    b.execute("INSERT INTO settings VALUES ('y', '2', 't')")   # 等锁，不报 database is locked
    assert 0.8 < time.monotonic() - t0 < 5
    th.join()


def test_download_identity_migration_orphans_unverified_rows(home, monkeypatch):
    from megent.db import SCHEMA_VERSION, _migration_files, _py_steps

    legacy = [(n, body) for n, body in _migration_files() if n < 54]
    legacy_steps = {n: fn for n, fn in _py_steps().items() if n < 54}
    with closing(connect(home.db)) as database:
        with monkeypatch.context() as patch:
            patch.setattr("megent.db._migration_files", lambda: legacy)
            patch.setattr("megent.db._py_steps", lambda: legacy_steps)
            assert migrate(database) == 53
        database.execute(
            "INSERT INTO computer_downloads (drawer, inode, name, task_id, complete, seen_at) "
            "VALUES ('work', 12, 'bill.pdf', 'old-task', 1, 'now')"
        )
        assert migrate(database) == SCHEMA_VERSION == 69
        assert database.execute("SELECT name, task_id, device, creation FROM computer_downloads").fetchone() == (
            "bill.pdf", None, None, None,
        )
