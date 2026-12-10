"""Python 数据库迁移步骤（需要重建表约束或改写 JSON 字段时使用）。"""
from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable


def rebuild_table(conn: sqlite3.Connection, table: str,
                  transform_sql: Callable[[str], str], select: str) -> None:
    """SQLite 官方 12 步表重建。调用方须在事务外关 foreign_keys、事务内调用，之后做 foreign_key_check。"""
    row = conn.execute(
        "SELECT sql FROM sqlite_schema WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if row is None or not row[0]:
        raise RuntimeError(f"table {table!r} not found")
    create_sql: str = row[0]
    # Deleted rows still reserve identifiers: old task histories can retain those IDs.
    sequence = (conn.execute("SELECT seq FROM sqlite_sequence WHERE name=?", (table,)).fetchone()
                if "AUTOINCREMENT" in create_sql.upper() else None)

    info = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    cols = [r[1] for r in info]
    has_int_pk = any(r[2].upper() == "INTEGER" and r[5] == 1 for r in info)

    extras = [
        r[0] for r in conn.execute(
            "SELECT sql FROM sqlite_schema WHERE type IN ('index', 'trigger') AND tbl_name=? AND sql IS NOT NULL",
            (table,),
        ).fetchall()
    ]

    new_name = f"{table}__new"
    # Replace only the table name right after CREATE TABLE [IF NOT EXISTS]
    renamed = re.sub(
        rf"(CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?)(?:`?\"?\[?){re.escape(table)}(?:`?\"?\]?)",
        rf'\1"{new_name}"',
        create_sql,
        count=1,
        flags=re.IGNORECASE,
    )
    if renamed == create_sql:
        raise RuntimeError(f"failed to rename table {table!r} in CREATE SQL")
    new_create_sql = transform_sql(renamed)

    conn.execute(new_create_sql)
    if has_int_pk:
        col_list = ", ".join(f'"{c}"' for c in cols)
        sel_expr = select
    else:
        col_list = "rowid, " + ", ".join(f'"{c}"' for c in cols)
        sel_expr = f"rowid, {select}"

    conn.execute(f'INSERT INTO "{new_name}" ({col_list}) SELECT {sel_expr} FROM "{table}"')
    conn.execute(f'DROP TABLE "{table}"')
    conn.execute(f'ALTER TABLE "{new_name}" RENAME TO "{table}"')
    if sequence is not None:
        current_sequence = conn.execute("SELECT seq FROM sqlite_sequence WHERE name=?", (table,)).fetchone()
        if current_sequence is None:
            conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (table, sequence[0]))
        else:
            conn.execute("UPDATE sqlite_sequence SET seq = max(seq, ?) WHERE name=?", (sequence[0], table))
    for extra_sql in extras:
        conn.execute(extra_sql)


def _select_replace(conn: sqlite3.Connection, table: str, col: str) -> str:
    cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()]
    parts = []
    for c in cols:
        if c == col:
            parts.append(f"CASE WHEN \"{c}\"='bank' THEN 'work' ELSE \"{c}\" END")
        else:
            parts.append(f'"{c}"')
    return ", ".join(parts)


def _replace_bank_check(sql: str) -> str:
    assert "'bank'" in sql, f"expected 'bank' in table SQL: {sql}"
    return sql.replace("'bank'", "'work'")


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def drawer_work(conn: sqlite3.Connection) -> None:
    """迁移 45：抽屉 bank → work（重建 9 张带 CHECK 的表、更新无 CHECK 列、改写 JSON 里的抽屉值）。"""
    # 1. 九张带 CHECK 的表
    check_tables = (
        ("tasks", "drawer"),
        ("materials", "drawer"),
        ("memory_records", "drawer"),
        ("ask_items", "drawer"),
        ("sketch_lines", "segment"),
        ("exam_items", "drawer"),
        ("work_notes", "drawer"),
        ("task_summaries", "drawer"),
        ("schedules", "drawer"),
    )
    for table, col in check_tables:
        if _table_exists(conn, table):
            rebuild_table(conn, table, _replace_bank_check, _select_replace(conn, table, col))

    # 2. 不带 CHECK 但存抽屉值的列
    for table in ("habits", "habit_observations", "habit_blocks", "recipient_categories", "drafts_out"):
        if _table_exists(conn, table):
            conn.execute(f'UPDATE "{table}" SET drawer=\'work\' WHERE drawer=\'bank\'')
    if _table_exists(conn, "drawer_changes"):
        conn.execute("UPDATE drawer_changes SET from_drawer='work' WHERE from_drawer='bank'")
        conn.execute("UPDATE drawer_changes SET to_drawer='work' WHERE to_drawer='bank'")

    # 3. JSON 里的抽屉值
    if _table_exists(conn, "cards"):
        for cid, kind, raw in conn.execute("SELECT id, kind, data FROM cards").fetchall():
            try:
                data = json.loads(raw)
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            changed = False
            if data.get("drawer") == "bank":
                data["drawer"] = "work"
                changed = True
            if kind in ("habit", "habit_edit", "habit_revise"):
                scene = data.get("scene")
                if isinstance(scene, list) and scene and scene[0] == "bank":
                    scene[0] = "work"
                    changed = True
            if changed:
                conn.execute("UPDATE cards SET data=? WHERE id=?",
                             (json.dumps(data, ensure_ascii=False), cid))

    if _table_exists(conn, "schedules"):
        cols = {r[1] for r in conn.execute("PRAGMA table_info(schedules)").fetchall()}
        for col in ("parsed", "rule"):
            if col not in cols:
                continue
            for sid, raw in conn.execute(f'SELECT id, "{col}" FROM schedules WHERE "{col}" IS NOT NULL').fetchall():
                try:
                    obj = json.loads(raw)
                except Exception:
                    continue
                if isinstance(obj, dict) and obj.get("drawer_hint") == "bank":
                    obj["drawer_hint"] = "work"
                    conn.execute(f'UPDATE schedules SET "{col}"=? WHERE id=?',
                                 (json.dumps(obj, ensure_ascii=False), sid))

    if _table_exists(conn, "import_runs"):
        for rid, inv_raw, sel_raw in conn.execute("SELECT id, inventory, selection FROM import_runs").fetchall():
            if inv_raw:
                try:
                    inv = json.loads(inv_raw)
                except Exception:
                    inv = None
                if isinstance(inv, dict):
                    changed = False
                    for src in inv.get("sources") or ():
                        if isinstance(src, dict) and src.get("default_drawer") == "bank":
                            src["default_drawer"] = "work"
                            changed = True
                    if changed:
                        conn.execute("UPDATE import_runs SET inventory=? WHERE id=?",
                                     (json.dumps(inv, ensure_ascii=False), rid))
            if sel_raw:
                try:
                    sel = json.loads(sel_raw)
                except Exception:
                    sel = None
                if isinstance(sel, dict) and isinstance(sel.get("drawers"), dict):
                    changed = False
                    for k, v in list(sel["drawers"].items()):
                        if v == "bank":
                            sel["drawers"][k] = "work"
                            changed = True
                    if changed:
                        conn.execute("UPDATE import_runs SET selection=? WHERE id=?",
                                     (json.dumps(sel, ensure_ascii=False), rid))

    if _table_exists(conn, "settings"):
        row = conn.execute("SELECT value FROM settings WHERE key='mail.accounts'").fetchone()
        if row:
            try:
                accs = json.loads(row[0])
            except Exception:
                accs = None
            if isinstance(accs, list):
                changed = False
                for a in accs:
                    if isinstance(a, dict) and a.get("drawer") == "bank":
                        a["drawer"] = "work"
                        changed = True
                if changed:
                    conn.execute("UPDATE settings SET value=? WHERE key='mail.accounts'",
                                 (json.dumps(accs, ensure_ascii=False),))
        row = conn.execute("SELECT value FROM settings WHERE key='import.drawers'").fetchone()
        if row:
            try:
                mp = json.loads(row[0])
            except Exception:
                mp = None
            if isinstance(mp, dict):
                changed = False
                for k, v in list(mp.items()):
                    if v == "bank":
                        mp[k] = "work"
                        changed = True
                if changed:
                    conn.execute("UPDATE settings SET value=? WHERE key='import.drawers'",
                                 (json.dumps(mp, ensure_ascii=False),))


_OUTBOUND_V53 = ("'mail_send', 'mail_trash', 'connector_call', 'file_write', "
                 "'computer_act', 'computer_upload'")


def _add_computer_kinds(sql: str) -> str:
    """只换 kind IN (...) 那一处：'file_write') → 'file_write', 'computer_act', 'computer_upload')。"""
    assert sql.count("'file_write')") == 1, f"expected one 'file_write') in actions SQL: {sql}"
    return sql.replace("'file_write')", "'file_write', 'computer_act', 'computer_upload')")


def computer_kinds(conn: sqlite3.Connection) -> None:
    """迁移 53：actions.kind 允许 computer_act、computer_upload；对外动作索引一起加上。"""
    rebuild_table(conn, "actions", _add_computer_kinds, "*")
    conn.execute("DROP INDEX IF EXISTS actions_outbound")
    conn.execute(f"CREATE INDEX actions_outbound ON actions(sent_at) WHERE kind IN ({_OUTBOUND_V53})")


def _expand_connectors_v5(sql: str) -> str:
    old_src = "CHECK (source IN ('npm', 'pypi'))"
    new_src = "CHECK (source IN ('npm', 'pypi', 'remote', 'command'))"
    old_st = "CHECK (status IN ('installed', 'authorized', 'removed'))"
    new_st = "CHECK (status IN ('installed', 'authorized', 'removed', 'awaiting_login', 'login_expired', 'error'))"
    if sql.count(old_src) != 1 or sql.count(old_st) != 1:
        raise RuntimeError(f"unexpected connectors CHECK constraints in SQL: {sql}")
    return sql.replace(old_src, new_src, 1).replace(old_st, new_st, 1)


def connectors_v5(conn: sqlite3.Connection) -> None:
    """迁移 56：connectors 允许 remote/command 来源以及 awaiting_login/login_expired/error 状态。"""
    rebuild_table(conn, "connectors", _expand_connectors_v5, "*")


def _add_plugin_origin_skills(sql: str) -> str:
    old = "CHECK (origin IN ('file', 'url', 'export'))"
    new = "CHECK (origin IN ('file', 'url', 'export', 'plugin'))"
    if sql.count(old) != 1:
        raise RuntimeError(f"unexpected skills origin CHECK in SQL: {sql}")
    return sql.replace(old, new, 1)


def _add_plugin_origin_connectors(sql: str) -> str:
    old = "'registry', 'pasted', 'url'"
    new = "'registry', 'pasted', 'url', 'plugin'"
    if sql.count(old) != 1:
        raise RuntimeError(f"unexpected connectors origin CHECK in SQL: {sql}")
    return sql.replace(old, new, 1)


def plugins_origin(conn: sqlite3.Connection) -> None:
    """迁移 57：skills.origin、connectors.origin 允许 'plugin'。seq 是全文索引 rowid，原样保留。"""
    rebuild_table(conn, "skills", _add_plugin_origin_skills, "*")
    rebuild_table(conn, "connectors", _add_plugin_origin_connectors, "*")


def user_rename(conn: sqlite3.Connection) -> None:
    """Migration 59: replace legacy personal markers, preserving rows, indexes and triggers."""
    legacy = "j" + "c"
    old_literal = "'" + legacy + "'"
    for table, column in (("materials", "author_class"), ("material_chunks", "author"),
                          ("connectors", "added_by"), ("connector_events", "by"),
                          ("skills", "disabled_reason")):
        row = conn.execute("SELECT sql FROM sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone()
        if row is None or old_literal not in row[0]:
            continue
        cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
        # Identifiers and the historical literal are fixed in this migration, never user supplied.
        select = ", ".join(f'CASE WHEN "{c}"={old_literal} THEN \'user\' ELSE "{c}" END'
                           if c == column else f'"{c}"' for c in cols)
        rebuild_table(conn, table, lambda sql: sql.replace(old_literal, "'user'"), select)
    if _table_exists(conn, "exam_blind"):
        old_column = legacy + "_side"
        if old_column in {r[1] for r in conn.execute("PRAGMA table_info(exam_blind)")}:
            conn.execute(f'ALTER TABLE exam_blind RENAME COLUMN "{old_column}" TO user_side')


def personas_single_rows(conn: sqlite3.Connection) -> None:
    """迁移 61：sketch_meta、habit_learning_state 改成每人格一行；habit_blocks 主键带上 persona_id。"""
    if _table_exists(conn, "sketch_meta") and "id" in {r[1] for r in conn.execute("PRAGMA table_info(sketch_meta)")}:
        conn.execute(
            "CREATE TABLE sketch_meta__new ("
            "  persona_id TEXT PRIMARY KEY,"
            "  generation INTEGER NOT NULL,"
            "  generated_at TEXT,"
            "  template_version TEXT,"
            "  model TEXT"
            ")"
        )
        conn.execute(
            "INSERT INTO sketch_meta__new (persona_id, generation, generated_at, template_version, model) "
            "SELECT 'pe_me', generation, generated_at, template_version, model FROM sketch_meta"
        )
        conn.execute("DROP TABLE sketch_meta")
        conn.execute("ALTER TABLE sketch_meta__new RENAME TO sketch_meta")
    if _table_exists(conn, "habit_learning_state") and "id" in {
        r[1] for r in conn.execute("PRAGMA table_info(habit_learning_state)")
    }:
        conn.execute(
            "CREATE TABLE habit_learning_state__new ("
            "  persona_id TEXT PRIMARY KEY,"
            "  feedback_after INTEGER NOT NULL"
            ")"
        )
        conn.execute(
            "INSERT INTO habit_learning_state__new (persona_id, feedback_after) "
            "SELECT 'pe_me', feedback_after FROM habit_learning_state"
        )
        conn.execute("DROP TABLE habit_learning_state")
        conn.execute("ALTER TABLE habit_learning_state__new RENAME TO habit_learning_state")
    if _table_exists(conn, "habit_blocks"):
        conn.execute(
            "CREATE TABLE habit_blocks__new ("
            "  persona_id TEXT NOT NULL DEFAULT 'pe_me',"
            "  drawer TEXT NOT NULL,"
            "  task_type TEXT NOT NULL,"
            "  audience TEXT NOT NULL,"
            "  audience_value TEXT NOT NULL DEFAULT '',"
            "  purpose TEXT NOT NULL,"
            "  language TEXT NOT NULL DEFAULT '',"
            "  aspect TEXT NOT NULL,"
            "  scope TEXT NOT NULL CHECK (scope IN ('this', 'kind')),"
            "  practice_hash TEXT NOT NULL DEFAULT '',"
            "  at TEXT NOT NULL,"
            "  PRIMARY KEY (persona_id, drawer, task_type, audience, audience_value, purpose, language, aspect, practice_hash)"
            ")"
        )
        conn.execute(
            "INSERT INTO habit_blocks__new (persona_id, drawer, task_type, audience, audience_value, purpose, language, aspect, scope, practice_hash, at) "
            "SELECT persona_id, drawer, task_type, audience, audience_value, purpose, language, aspect, scope, practice_hash, at FROM habit_blocks"
        )
        conn.execute("DROP TABLE habit_blocks")
        conn.execute("ALTER TABLE habit_blocks__new RENAME TO habit_blocks")
        conn.execute("CREATE INDEX habit_blocks_persona ON habit_blocks(persona_id)")


def _task_id_nullable(sql: str) -> str:
    out, n = re.subn(r"\btask_id\s+TEXT\s+NOT\s+NULL", "task_id TEXT", sql, count=1, flags=re.IGNORECASE)
    assert n == 1, f"expected task_id NOT NULL in work_notes SQL: {sql}"
    return out


def notes_author(conn: sqlite3.Connection) -> None:
    """迁移 62：经验记"谁写的"（agent / user）；用户新建的经验不属于任务，task_id 可为空。"""
    if not _table_exists(conn, "work_notes"):
        return
    cols = ", ".join(f'"{r[1]}"' for r in conn.execute('PRAGMA table_info("work_notes")').fetchall())
    rebuild_table(conn, "work_notes", _task_id_nullable, cols)
    conn.execute("ALTER TABLE work_notes ADD COLUMN author TEXT NOT NULL DEFAULT 'agent' "
                 "CHECK (author IN ('agent', 'user'))")


def _add_builtin_origin_skills(sql: str) -> str:
    old = "CHECK (origin IN ('file', 'url', 'export', 'plugin'))"
    new = "CHECK (origin IN ('file', 'url', 'export', 'plugin', 'builtin'))"
    if sql.count(old) != 1:
        raise RuntimeError(f"unexpected skills origin CHECK in SQL: {sql}")
    return sql.replace(old, new, 1)


def skills_builtin_origin(conn: sqlite3.Connection) -> None:
    """迁移 68：skills.origin 允许 'builtin'（随 MEgent 一起发的预置技能包）。seq 是全文索引 rowid，原样保留。"""
    rebuild_table(conn, "skills", _add_builtin_origin_skills, "*")


def _add_both_drawer_skills(sql: str) -> str:
    old = "CHECK (drawer IN ('work', 'personal'))"
    new = "CHECK (drawer IN ('work', 'personal', 'both'))"
    if sql.count(old) != 1:
        raise RuntimeError(f"unexpected skills drawer CHECK in SQL: {sql}")
    return sql.replace(old, new, 1)


def skills_both_drawers(conn: sqlite3.Connection) -> None:
    """迁移 69：技能包可以两个抽屉都用（drawer='both'）。seq 是全文索引 rowid，原样保留。"""
    rebuild_table(conn, "skills", _add_both_drawer_skills, "*")


STEPS: dict[int, Callable[[sqlite3.Connection], None]] = {
    45: drawer_work,
    53: computer_kinds,
    56: connectors_v5,
    57: plugins_origin,
    59: user_rename,
    61: personas_single_rows,
    62: notes_author,
    68: skills_builtin_origin,
    69: skills_both_drawers,
}
