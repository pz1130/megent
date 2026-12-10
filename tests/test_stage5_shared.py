# tests/test_stage5_shared.py
import json
import sqlite3
from pathlib import Path

import pytest

import megent.db as dbmod
from megent.db import SCHEMA_VERSION, connect, migrate
from megent.harness import limits
from megent.i18n import placeholders_of


def test_limits():
    assert limits.SSE_IDLE_TIMEOUT_S == 60.0 and limits.SSE_MESSAGE_MAX_BYTES == 4_000_000
    assert limits.NET_CONNECT_TIMEOUT_S == 10.0 and limits.NET_META_TIMEOUT_S == 20.0
    assert limits.NET_META_MAX_BYTES == 1_000_000 and limits.NET_MAX_REDIRECTS == 3
    assert limits.SKILL_MAX_BYTES == 10_000_000 and limits.SKILL_MAX_FILES == 200
    assert limits.SKILL_DOWNLOAD_MAX_REDIRECTS == 5 and limits.SKILL_DOWNLOAD_TIMEOUT_S == 30.0
    assert limits.SKILL_CATALOG_MAX == 20 and limits.SKILL_CATALOG_CHARS == 2000
    assert limits.SKILL_READ_MAX_CHARS == 20_000 and limits.SKILL_FIND_PAGE == 20
    assert limits.OAUTH_LOGIN_TTL_S == 600.0 and limits.LOGIN_EXPIRED_NOTICE_EVERY_S == 86400.0
    assert limits.SKILL_DRAFT_KEEP_S == 30 * 86400


def test_paths(home):
    for p in (home.skills_dir, home.skill_drafts_dir, home.skill_staging_dir):
        assert p.is_dir() and (p.stat().st_mode & 0o777) == 0o700


def test_schema_version_and_tables(conn):
    assert SCHEMA_VERSION == 69
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type IN ('table', 'index')")}
    for t in (
        "connector_events", "skills", "skill_fts", "skill_uses", "skill_imports",
        "skill_drafts", "skill_draft_sources", "skill_exports", "skill_hints",
    ):
        assert t in names, t
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, created_at)"
        " VALUES ('k_00000009', 'r', 'r', 'remote', '', '', 'work', 'awaiting_login', 'x')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, created_at)"
            " VALUES ('k_0000000a', 'q', 'q', 'remote', '', '', 'work', 'weird', 'x')"
        )


def test_stage3_connectors_survive_migration(tmp_path):
    c = connect(tmp_path / "m.db")
    real_files, real_steps = dbmod._migration_files, dict(dbmod._py_steps())
    try:
        dbmod._migration_files = lambda: [(n, s) for n, s in real_files() if n <= 54]
        dbmod._py_steps = lambda: {n: fn for n, fn in real_steps.items() if n <= 54}
        migrate(c)
        c.execute(
            "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, created_at,"
            " installed_by_task) VALUES ('k_00000001', 'a/x', 'x', 'npm', 'p', '1', 'work', 'authorized', 'x', NULL)"
        )
        c.execute(
            "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, created_at,"
            " installed_by_task) VALUES ('k_00000002', 'a/y', 'y', 'pypi', 'q', '2', 'personal', 'installed', 'x', 't_1')"
        )
        c.execute("INSERT INTO connector_functions VALUES ('k_00000001', 'f', 'd', '{}', '{}', 1, 1)")
    finally:
        dbmod._migration_files, dbmod._py_steps = real_files, lambda: real_steps
    migrate(c)
    rows = c.execute(
        "SELECT id, kind, added_by, enabled, auth, origin, auth_epoch, status FROM connectors ORDER BY id"
    ).fetchall()
    assert rows == [
        ("k_00000001", "local_managed", "user", 1, "none", "registry", 0, "authorized"),
        ("k_00000002", "local_managed", "agent", 1, "none", "registry", 0, "installed"),
    ]
    assert c.execute("SELECT enabled FROM connector_functions").fetchone() == (1,)
    assert c.execute("PRAGMA foreign_key_check").fetchall() == []


def test_i18n_keys_in_both_languages():
    zh = json.loads(Path("src/megent/i18n/zh-Hans.json").read_text())
    en = json.loads(Path("src/megent/i18n/en.json").read_text())
    for key in (
        "connector.status.awaiting_tiers", "connector.card.remote_added", "connector.next.error",
        "reason.relogin", "approval.relogin", "skill.scripts_permissions", "skill.draft_dropped",
        "skill.export_footer_used", "cmd.skill_export", "cmd.skill_import", "cmd.skill_hint_decline",
        "connector.embedded_secret_refused",
    ):
        assert key in zh and key in en, key
        assert placeholders_of(zh[key]) == placeholders_of(en[key]), key


def test_dependencies_pinned():
    text = Path("pyproject.toml").read_text()
    assert '"httpx==0.28.1"' in text and '"pyyaml==6.0.3"' in text
