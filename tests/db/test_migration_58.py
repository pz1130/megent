import sqlite3

import pytest

from megent.db import SCHEMA_VERSION, migrate


def test_schema_version_is_58(conn):
    assert SCHEMA_VERSION == 69
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 69


def test_origin_allows_plugin(conn):
    conn.execute(
        "INSERT INTO skills (id, name, description, origin, drawer, from_others, has_scripts, tree_sha256, body, created_at)"
        " VALUES ('s_00000001', 'a', 'd', 'plugin', 'work', 1, 0, 'x', '', 't')"
    )
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, created_at, origin)"
        " VALUES ('k_00000001', 'n', 'n', 'remote', '', '', 'work', 'installed', 't', 'plugin')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO skills (id, name, description, origin, drawer, from_others, has_scripts, tree_sha256, body, created_at)"
            " VALUES ('s_00000002', 'b', 'd', 'nope', 'work', 1, 0, 'x', '', 't')"
        )


def test_plugin_tables_and_columns(conn):
    conn.execute(
        "INSERT INTO plugins (id, name, version, description, author, source, url, drawer, tree_sha256, imported_at, updated_at)"
        " VALUES ('p_00000001', 'legal', '1.0.2', 'd', 'Anthropic', 'file', NULL, 'work', 'x', 't', 't')"
    )
    row = conn.execute("SELECT enabled, skipped, failed, deleted_parts FROM plugins").fetchone()
    assert row == (1, "[]", "[]", "[]")
    conn.execute(
        "INSERT INTO plugin_connectors (plugin_id, connector_id, orig_name, created_by_plugin, config_key)"
        " VALUES ('p_00000001', 'k_00000009', 'Slack', 1, 'ck')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO plugin_connectors (plugin_id, connector_id, orig_name, created_by_plugin, config_key)"
            " VALUES ('p_00000001', 'k_00000009', 'Slack', 0, 'ck')"
        )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(skills)")}
    assert "plugin_id" in cols
    assert "plugin_root" in {r[1] for r in conn.execute("PRAGMA table_info(connectors)")}
    assert conn.execute("SELECT dflt_value FROM pragma_table_info('skill_imports') WHERE name='kind'").fetchone()[0] == "'skills'"


def test_skill_fts_rowids_survive_rebuild(tmp_path):
    from megent.db import connect
    c = connect(tmp_path / "m.db")
    c.execute("PRAGMA user_version=0")
    migrate(c)
    assert c.execute("SELECT count(*) FROM skills").fetchone()[0] == 0
    assert c.execute("PRAGMA foreign_key_check").fetchall() == []
