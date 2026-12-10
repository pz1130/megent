"""SQLite 连接、只进不退的迁移、可嵌套事务、能力检查（第 2.5、8.8、10 节）。"""
from __future__ import annotations

import importlib.resources as resources
import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 69


class SchemaTooNew(Exception):
    """数据库比这份程序新：拒绝打开，免得把新数据写坏。"""


def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA secure_delete=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return conn


def _migration_files() -> list[tuple[int, str]]:
    """读 megent.db.migrations 里的 NNNN_*.sql，按编号排序。单独成函数方便测试替换。"""
    from megent.db import migrations
    files = [(int(p.name[:4]), p.read_text(encoding="utf-8"))
             for p in resources.files(migrations).iterdir() if p.name.endswith(".sql")]
    return sorted(files)


def _py_steps():
    from megent.db.py_migrations import STEPS
    return STEPS


def migrate(conn: sqlite3.Connection) -> int:
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    if current > SCHEMA_VERSION:
        raise SchemaTooNew(f"database schema {current} is newer than supported {SCHEMA_VERSION}")
    sql_map = dict(_migration_files())
    py_map = _py_steps()
    versions = sorted(set(sql_map) | set(py_map))
    for n in versions:
        if n <= current:
            continue
        if n in sql_map:
            try:
                conn.executescript(f"BEGIN IMMEDIATE;\n{sql_map[n]}\nPRAGMA user_version={n};\nCOMMIT;")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass  # 没有事务可回滚
                raise
        else:
            conn.execute("PRAGMA foreign_keys=OFF")
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    py_map[n](conn)
                    bad = conn.execute("PRAGMA foreign_key_check").fetchall()
                    if bad:
                        raise sqlite3.IntegrityError(f"foreign_key_check failed after migration {n}: {bad[:5]}")
                    conn.execute(f"PRAGMA user_version={n}")
                    conn.execute("COMMIT")
                except BaseException:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
            finally:
                conn.execute("PRAGMA foreign_keys=ON")
        current = n
    if current >= 14:
        _backfill_stage1_indexes(conn)
    return current


@contextmanager
def transaction(conn: sqlite3.Connection):
    """BEGIN IMMEDIATE … COMMIT；异常则 ROLLBACK 并重新抛出。可嵌套：已在事务里就直接放行，由最外层提交或回滚。"""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def _backfill_stage1_indexes(conn: sqlite3.Connection) -> None:
    # 已升级到 v14 的数据库也需要补入阶段 0 历史，并清理早期材料索引。
    marker = "stage1_index_backfill"
    with transaction(conn):
        conn.execute("CREATE TABLE IF NOT EXISTS migration_tasks (name TEXT PRIMARY KEY)")
        if conn.execute("SELECT 1 FROM migration_tasks WHERE name=?", (marker,)).fetchone():
            return
        now = now_iso()
        conn.execute(
            "INSERT INTO index_jobs (target, object_id, created_at) "
            "SELECT 'history', CAST(e.id AS TEXT), ? FROM entries e JOIN sessions s ON s.id=e.session_id "
            "WHERE s.kind='task' AND e.deleted=0 AND e.kind IN "
            "('user_message','model_text','tool_result','compaction') "
            "AND NOT EXISTS (SELECT 1 FROM history_fts f WHERE f.rowid=e.id) "
            "AND e.id NOT IN (SELECT CAST(object_id AS INTEGER) FROM index_jobs "
            "WHERE done_at IS NULL AND target='history')", (now,))
        conn.execute(
            "DELETE FROM material_fts WHERE rowid IN (SELECT c.id FROM material_chunks c "
            "JOIN materials m ON m.id=c.material_id WHERE m.status<>'active')")
        conn.execute("INSERT INTO migration_tasks (name) VALUES (?)", (marker,))


@dataclass(frozen=True)
class Capabilities:
    version: tuple[int, int, int]
    fts5: bool
    secure_delete: bool


def capabilities(conn: sqlite3.Connection) -> Capabilities:
    opts = {r[0] for r in conn.execute("PRAGMA compile_options")}
    fts5 = "ENABLE_FTS5" in opts
    if not fts5:
        try:
            conn.execute("CREATE VIRTUAL TABLE temp.t USING fts5(x)")
            conn.execute("DROP TABLE temp.t")
            fts5 = True
        except sqlite3.Error:
            fts5 = False
    conn.execute("PRAGMA secure_delete=ON")
    secure = conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
    return Capabilities(tuple(sqlite3.sqlite_version_info[:3]), fts5, secure)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
