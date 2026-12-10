import sqlite3

import pytest

from megent.db import SCHEMA_VERSION
from megent.db.py_migrations import user_rename

OLD_USER = "j" + "c"
OLD_SIDE = OLD_USER + "_side"

LEGACY = """
CREATE TABLE materials (id INTEGER PRIMARY KEY, author_class TEXT NOT NULL CHECK (author_class IN ('{old_user}', 'other', 'mixed')));
CREATE TABLE material_chunks (id INTEGER PRIMARY KEY, author TEXT NOT NULL CHECK (author IN ('{old_user}', 'other')));
CREATE TABLE connectors (id TEXT PRIMARY KEY, added_by TEXT NOT NULL DEFAULT 'agent' CHECK (added_by IN ('{old_user}', 'agent')));
CREATE TABLE connector_events (id INTEGER PRIMARY KEY, by TEXT NOT NULL CHECK (by IN ('{old_user}', 'agent', 'system')));
CREATE TABLE skills (id TEXT PRIMARY KEY, disabled_reason TEXT CHECK (disabled_reason IN ('{old_user}', 'tampered')));
CREATE TABLE exam_blind (card_id TEXT PRIMARY KEY, {old_side} TEXT NOT NULL CHECK ({old_side} IN ('a', 'b')));
INSERT INTO materials VALUES (1, '{old_user}'), (2, 'other');
INSERT INTO material_chunks VALUES (1, '{old_user}');
INSERT INTO connectors VALUES ('k1', '{old_user}'), ('k2', 'agent');
INSERT INTO connector_events VALUES (1, '{old_user}');
INSERT INTO skills VALUES ('s1', '{old_user}'), ('s2', NULL);
INSERT INTO exam_blind VALUES ('c1', 'a');
"""


@pytest.fixture
def legacy():
    c = sqlite3.connect(":memory:", isolation_level=None)
    c.executescript(LEGACY.replace("{old_user}", OLD_USER).replace("{old_side}", OLD_SIDE))
    return c


def test_schema_version_is_59(conn):
    assert SCHEMA_VERSION == 69
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 69


def test_values_and_checks_become_user(legacy):
    legacy.execute("BEGIN")
    user_rename(legacy)
    legacy.execute("COMMIT")
    assert legacy.execute("SELECT author_class FROM materials ORDER BY id").fetchall() == [("user",), ("other",)]
    assert legacy.execute("SELECT author FROM material_chunks").fetchall() == [("user",)]
    assert legacy.execute("SELECT added_by FROM connectors ORDER BY id").fetchall() == [("user",), ("agent",)]
    assert legacy.execute("SELECT by FROM connector_events").fetchall() == [("user",)]
    assert legacy.execute("SELECT disabled_reason FROM skills ORDER BY id").fetchall() == [("user",), (None,)]
    assert legacy.execute("SELECT user_side FROM exam_blind").fetchall() == [("a",)]
    with pytest.raises(sqlite3.IntegrityError):
        legacy.execute("INSERT INTO connectors VALUES (?, ?)", ("k3", OLD_USER))
    schema = " ".join(r[0] for r in legacy.execute("SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL"))
    assert ("'" + OLD_USER + "'") not in schema and OLD_SIDE not in schema


def test_rerun_on_fresh_schema_is_noop(conn):
    conn.execute("BEGIN")
    user_rename(conn)            # 新装的库已经是 user：不报错、不改东西
    conn.execute("COMMIT")
    schema = " ".join(r[0] for r in conn.execute("SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL"))
    assert ("'" + OLD_USER + "'") not in schema and OLD_SIDE not in schema


@pytest.mark.parametrize("table,column,pk", [("material_chunks", "author", "id"),
                                            ("connector_events", "by", "id"),
                                            ("skills", "disabled_reason", "seq")])
@pytest.mark.parametrize("empty", [False, True])
def test_autoincrement_never_reuses_deleted_identifier(table, column, pk, empty):
    c = sqlite3.connect(":memory:", isolation_level=None)
    c.execute(f'CREATE TABLE "{table}" ("{pk}" INTEGER PRIMARY KEY AUTOINCREMENT, '
              f'"{column}" TEXT CHECK ("{column}" IN (\'{OLD_USER}\', \'other\')))')
    c.execute(f'CREATE INDEX kept_index ON "{table}" ("{column}")')
    c.execute('CREATE TABLE audit (value TEXT)')
    c.execute(f'CREATE TRIGGER kept_trigger AFTER INSERT ON "{table}" '
              f'BEGIN INSERT INTO audit VALUES (new."{column}"); END')
    c.execute(f'INSERT INTO "{table}" ("{column}") VALUES (?), (?)', (OLD_USER, OLD_USER))
    c.execute(f'DELETE FROM "{table}"' + ('' if empty else f' WHERE "{pk}"=2'))
    c.execute("BEGIN")
    user_rename(c)
    c.execute("COMMIT")
    c.execute(f'INSERT INTO "{table}" ("{column}") VALUES (\'user\')')
    assert c.execute(f'SELECT max("{pk}") FROM "{table}"').fetchone()[0] == 3
    assert c.execute('SELECT value FROM audit ORDER BY rowid DESC LIMIT 1').fetchone() == ("user",)
    assert c.execute("SELECT name FROM sqlite_schema WHERE type='index' AND name='kept_index'").fetchone()
    assert c.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    c.close()
