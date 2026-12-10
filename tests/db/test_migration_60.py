from contextlib import closing
import sqlite3

import pytest

from megent.db import SCHEMA_VERSION, _migration_files, _py_steps, connect, migrate

PERSONA_TABLES = (
    "memory_records",
    "ask_items",
    "sketch_lines",
    "work_notes",
    "task_summaries",
    "habits",
    "habit_observations",
    "habit_blocks",
    "materials",
    "import_runs",
    "tasks",
    "copyme_state",
    "copyme_turns",
)


def _cols(conn, table):
    return {r[1]: r for r in conn.execute(f'PRAGMA table_info("{table}")')}


def test_schema_version(conn):
    assert SCHEMA_VERSION == 69
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 69


def test_default_persona_row(conn):
    row = conn.execute("SELECT id, name, position, share_work, deleted_at FROM personas").fetchall()
    assert row == [("pe_me", "你", 0, 0, None)]


def test_persona_columns_default_to_me(conn):
    for table in PERSONA_TABLES:
        col = _cols(conn, table).get("persona_id")
        assert col is not None, table
        assert col[4] == "'pe_me'" and col[3] == 1, table


def test_share_work_check(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO personas (id, name, position, share_work, created_at) "
            "VALUES ('pe_00000001', 'x', 1, 2, 't')"
        )


def test_sketch_meta_and_learning_state_are_per_persona(conn):
    assert "persona_id" in _cols(conn, "sketch_meta") and "id" not in _cols(conn, "sketch_meta")
    assert "persona_id" in _cols(conn, "habit_learning_state") and "id" not in _cols(conn, "habit_learning_state")
    assert conn.execute("SELECT persona_id, generation FROM sketch_meta").fetchall() == [("pe_me", 0)]
    assert conn.execute("SELECT persona_id, feedback_after FROM habit_learning_state").fetchall() == [("pe_me", 0)]


def test_copyme_sessions_table(conn):
    assert set(_cols(conn, "copyme_sessions")) == {"owner", "persona_id", "started_at"}


def test_habit_blocks_pk_includes_persona(conn):
    conn.execute(
        "INSERT INTO habit_blocks (persona_id, drawer, task_type, audience, audience_value, purpose, language, aspect, scope, practice_hash, at) "
        "VALUES ('pe_me', 'work', 'email', 'all', '', 'other', '', 'tone', 'kind', '', 't')"
    )
    conn.execute(
        "INSERT INTO habit_blocks (persona_id, drawer, task_type, audience, audience_value, purpose, language, aspect, scope, practice_hash, at) "
        "VALUES ('pe_0000000a', 'work', 'email', 'all', '', 'other', '', 'tone', 'kind', '', 't')"
    )
    assert conn.execute("SELECT count(*) FROM habit_blocks").fetchone()[0] == 2


def test_upgrade_from_59_preserves_copyme_and_single_row_tables(tmp_path, monkeypatch):
    legacy = [(n, body) for n, body in _migration_files() if n < 60]
    legacy_steps = {n: fn for n, fn in _py_steps().items() if n < 60}
    with closing(connect(tmp_path / "upgrade.db")) as db:
        with monkeypatch.context() as patch:
            patch.setattr("megent.db._migration_files", lambda: legacy)
            patch.setattr("megent.db._py_steps", lambda: legacy_steps)
            assert migrate(db) == 59
        db.execute(
            "INSERT INTO sessions (id, task_id, created_at, kind) VALUES ('s_cm1', 'cm_abc', '2026-11-01T00:00:00Z', 'copy_me')"
        )
        db.execute("UPDATE sketch_meta SET generation=3, generated_at='2026-11-01T00:00:00Z' WHERE id=1")
        db.execute("UPDATE habit_learning_state SET feedback_after=5 WHERE id=1")
        assert migrate(db) == SCHEMA_VERSION == 69
        assert db.execute("SELECT owner, persona_id, started_at FROM copyme_sessions").fetchall() == [
            ("cm_abc", "pe_me", "2026-11-01T00:00:00Z")
        ]
        assert db.execute("SELECT persona_id, generation FROM sketch_meta").fetchall() == [("pe_me", 3)]
        assert db.execute("SELECT persona_id, feedback_after FROM habit_learning_state").fetchall() == [("pe_me", 5)]
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
