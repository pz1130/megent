# tests/skills/test_draft_forget.py
import pytest

from megent.db import transaction
from megent.outbox import Notifier
from megent.skills.forget import SkillDraftGuard
from tests.skills.test_export_gather import env as exporter_env  # noqa: F401  （导出夹具，换个名字免得和本文件冲突）


@pytest.fixture
def guard(conn, home):
    async def push(kind, data):
        pass
    g = SkillDraftGuard(conn, home)
    g.bind_notifier(Notifier(conn, lambda: [], push))
    return g


def draft(conn, home, did, sources, name="quarterly-deck"):
    conn.execute("INSERT INTO skill_drafts (id, root_task, task_id, drawer, name, status, replacements, created_at, updated_at)"
                 " VALUES (?, 't_1', 't_1', 'work', ?, 'ready', '[{\"original\": \"王建国\"}]', 'x', 'x')", (did, name))
    for kind, ref, version in sources:
        conn.execute("INSERT INTO skill_draft_sources VALUES (?, ?, ?, ?)", (did, kind, ref, version))
    (home.skill_drafts_dir / did / name).mkdir(parents=True)
    (home.skill_drafts_dir / did / name / "SKILL.md").write_text("x")


def record(conn, rid, version=1, status="active"):
    conn.execute("INSERT INTO memory_records (id, version, type, content, drawer, block, status, created_at, updated_at)"
                 " VALUES (?, ?, 'preference', '周报分点', 'work', 'speaking', ?, 'x', 'x')", (rid, version, status))


def test_forgetting_a_preference_drops_draft_and_replacement_table(guard, conn, home):
    record(conn, "m_1")
    draft(conn, home, "d_00000001", [("record", "m_1", 1)])
    conn.execute("INSERT INTO skill_exports (id, draft_id, name, drawer, from_others, exported_at)"
                 " VALUES ('e_1', 'd_00000001', 'quarterly-deck', 'work', 0, 'x')")
    assert guard.sweep() == []
    conn.execute("UPDATE memory_records SET status='deleted', version=2 WHERE id='m_1'")
    with transaction(conn):
        guard.on_record_dropped("m_1")
    assert conn.execute("SELECT count(*) FROM skill_drafts").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM skill_draft_sources").fetchone()[0] == 0
    assert not (home.skill_drafts_dir / "d_00000001").exists()
    assert conn.execute("SELECT draft_id, name FROM skill_exports").fetchone() == (None, "quarterly-deck")
    [oid] = guard.announcements()
    assert "skill.draft_dropped" in conn.execute("SELECT body FROM outgoing WHERE id=?", (oid,)).fetchone()[0]


def test_note_void_or_version_change_drops(guard, conn, home):
    conn.execute("INSERT INTO work_notes (id, drawer, topic, content, basis, task_id, status, version, created_at, updated_at)"
                 " VALUES ('n_000000000001', 'work', 't', 'c', '[]', 't_1', 'active', 1, 'x', 'x')")
    draft(conn, home, "d_00000002", [("note", "n_000000000001", 1)])
    conn.execute("UPDATE work_notes SET version=2 WHERE id='n_000000000001'")
    assert guard.sweep() == ["d_00000002"]


def test_entry_deleted_or_file_gone_drops(guard, conn, home, history):
    s = history.new_session("t_x")
    from megent.history.store import EntryKind as K
    eid = history.append(s, K.USER_MESSAGE, {"text": "做 PPT"}, role="user", channel="client")
    draft(conn, home, "d_00000003", [("entry", str(eid), None)])
    draft(conn, home, "d_00000004", [("file", "returned:" + "ab" + "0" * 62, None)])
    assert guard.sweep() == ["d_00000004"]              # 发回的文件已经不在
    conn.execute("UPDATE entries SET deleted=1 WHERE id=?", (eid,))
    with transaction(conn):
        guard.on_entries_dropped([eid])
    assert conn.execute("SELECT count(*) FROM skill_drafts").fetchone()[0] == 0


async def test_source_removed_after_preview_blocks_save_and_generate(exporter_env, tmp_path):
    ex, bg, task, conn, home = exporter_env
    from tests.skills.test_export_finish import ready_draft
    did, a = await ready_draft(exporter_env)
    ex.guard = SkillDraftGuard(conn, home)
    ex.guard.bind_notifier(ex._notifier)
    assert ex.draft_view(did)["status"] == "ready"                       # 预览已经打开
    conn.execute("UPDATE entries SET deleted=1 WHERE session_id=?", (a.session_id,))   # 之后来源被删
    with pytest.raises(KeyError):
        ex.generate(did, tmp_path, confirmed=True)
    assert list(tmp_path.glob("*.zip")) == [] and not (home.skill_drafts_dir / did).exists()
    with pytest.raises(KeyError):
        ex.save(did, {"SKILL.md": "x"})


async def test_note_version_change_after_preview_blocks_generate(exporter_env, tmp_path):
    ex, bg, task, conn, home = exporter_env
    from tests.skills.test_export_finish import ready_draft
    did, a = await ready_draft(exporter_env)
    conn.execute("INSERT INTO work_notes (id, drawer, topic, content, basis, task_id, status, version, created_at, updated_at)"
                 " VALUES ('n_00000000000a', 'work', 't', 'c', '[]', ?, 'active', 1, 'x', 'x')", (a.id,))
    conn.execute("INSERT INTO skill_draft_sources VALUES (?, 'note', 'n_00000000000a', 1)", (did,))
    ex.guard = SkillDraftGuard(conn, home)
    ex.guard.bind_notifier(ex._notifier)
    ex.draft_view(did)
    conn.execute("UPDATE work_notes SET version=2 WHERE id='n_00000000000a'")
    with pytest.raises(KeyError):
        ex.generate(did, tmp_path, confirmed=True)
    assert conn.execute("SELECT count(*) FROM outgoing WHERE body LIKE '%skill.draft_dropped%'").fetchone()[0] == 1


def test_forgetter_hooks_wired_in_offline_replay():
    from megent.skills.forget import skill_drops
    import inspect
    import megent.cli as cli
    assert "skill_drops" in inspect.getsource(cli)
    assert callable(skill_drops)
