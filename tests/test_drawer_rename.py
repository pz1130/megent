# tests/test_drawer_rename.py
import json
import sqlite3
import pytest
from megent.db import connect, migrate
from megent.drawers import Drawer, TASK_DRAWERS, resolve_task_drawer


def test_enum_and_parse():
    assert TASK_DRAWERS == (Drawer.WORK, Drawer.PERSONAL)
    assert Drawer.parse("bank") is Drawer.WORK and Drawer.parse("work") is Drawer.WORK
    assert Drawer.parse("both") is Drawer.BOTH
    with pytest.raises(ValueError):
        Drawer.parse("bnak")
    assert not hasattr(Drawer, "BANK")


def test_markers_accept_old_and_new_words():
    assert resolve_task_drawer("【工作】写周报").drawer is Drawer.WORK
    assert resolve_task_drawer("工作的事：采购流程").drawer is Drawer.WORK      # 旧说法照认
    assert resolve_task_drawer("审计要的材料", work_words=["审计"]).basis == "default_noted"


def _db_at_44(tmp_path):
    from megent import db as dbmod
    conn = connect(tmp_path / "m.db")
    real_files = dbmod._migration_files
    real_steps = dict(dbmod._py_steps())
    dbmod._migration_files = lambda: [(n, s) for n, s in real_files() if n <= 44]
    dbmod._py_steps = lambda: {n: fn for n, fn in real_steps.items() if n <= 44}
    try:
        migrate(conn)
    finally:
        dbmod._migration_files = real_files
        dbmod._py_steps = lambda: real_steps
    return conn


def test_migration_moves_rows_and_constraints(tmp_path):
    conn = _db_at_44(tmp_path)
    conn.execute("INSERT INTO sessions (id, task_id, kind, created_at) VALUES ('s1', 't1', 'task', 'x')")
    conn.execute("INSERT INTO tasks (id, session_id, title, state, generation, origin_channel, created_at, updated_at,"
                 " drawer) VALUES ('t1', 's1', '周报', 'done', 1, 'client', 'x', 'x', 'bank')")
    conn.execute("INSERT INTO drawer_changes (object_type, object_id, from_drawer, to_drawer, via, at)"
                 " VALUES ('task', 't1', 'personal', 'bank', 'said', 'x')")
    conn.commit()
    migrate(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] >= 45
    assert conn.execute("SELECT drawer FROM tasks WHERE id='t1'").fetchone()[0] == "work"
    assert conn.execute("SELECT to_drawer FROM drawer_changes").fetchone()[0] == "work"
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE tasks SET drawer='bank' WHERE id='t1'")
    for (sql,) in conn.execute("SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL"):
        assert "'bank'" not in sql, sql
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_old_habit_card_answers_into_work_after_migration(tmp_path):
    """升级前没回答的习惯卡（data.scene[0] = bank），升级后作答：建出的习惯记忆在 work。"""
    conn = _db_at_44(tmp_path)
    scene = ["bank", "email", "all", "", "reply", "zh", "format"]
    conn.execute("INSERT INTO cards (id, task_id, kind, prompt, options, data, status, created_at) VALUES "
                 "('c_h', NULL, 'habit', '{}', '[]', ?, 'open', 'x')",
                 (json.dumps({"scene": scene, "practice": "回信先写结论", "drawer": "bank"}),))
    conn.commit()
    migrate(conn)
    data = json.loads(conn.execute("SELECT data FROM cards WHERE id='c_h'").fetchone()[0])
    assert data["scene"][0] == "work" and data["drawer"] == "work"


def test_json_reader_tolerates_missed_bank():
    """迁移漏了的地方：读回来的 bank 经 Drawer.parse 也成了 work。"""
    from megent.habits.cards import scene_drawer         # 习惯卡读 scene[0] 的地方统一走它
    assert scene_drawer(["bank", "email"]) is Drawer.WORK


def test_i18n_has_no_bank_drawer():
    import json as j
    from pathlib import Path
    root = Path(__file__).parents[1] / "src/megent/i18n"
    for f in ("zh-Hans.json", "en.json"):
        d = j.loads((root / f).read_text())
        assert "drawer.bank" not in d and d["drawer.work"]
