import json
from datetime import datetime, timedelta, timezone

import pytest

from megent.memory.store import RecordStatus
from megent.weekly.changes import TidyChanges
from megent.weekly.tidy import Tidy


def iso(days_ago: int = 0) -> str:
    return (
        (datetime.now(timezone.utc) - timedelta(days=days_ago))
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


@pytest.fixture
def env(conn, memory, draft_of, redactor):
    from megent.harness.calls import ToolCallLog
    from megent.notes.store import NoteStore

    notes = NoteStore(conn, redactor, ToolCallLog(conn))
    changes = TidyChanges(conn, memory, notes)

    class NoSketch:
        regenerated = 0

        def lines(self):
            return []

        async def regenerate(self):
            NoSketch.regenerated += 1

    tidy = Tidy(conn, memory, notes, NoSketch(), None, None, changes)
    conn.execute(
        "INSERT INTO weekly_runs (drawer, week, status, started_at, since_at, until_at) "
        "VALUES ('personal', '2026-W47', 'running', 'x', '2000-01-01T00:00:00Z', '2999-01-01T00:00:00Z')"
    )
    return tidy, changes, memory, notes, draft_of, conn


def make(memory, draft_of, text: str, **kw) -> str:
    return memory.create(f"req-{text}", draft_of(text, **{"drawer": "personal", **kw})).record_id


def test_near_same_merged_keeps_older_and_sources(env):
    tidy, changes, memory, notes, draft_of, conn = env
    old = make(memory, draft_of, "给审计回邮件要编号列出所需材料")
    new = make(memory, draft_of, "给审计回邮件，要编号列出所需材料。")
    far = make(memory, draft_of, "周报每周五发")
    assert tidy.merge_near_same(1, "personal", iso(7)) == 1
    assert memory.get(new).status is RecordStatus.SUPERSEDED
    assert memory.get(old).status is RecordStatus.ACTIVE
    assert len(memory.get(old).sources) == 2
    assert memory.get(far).status is RecordStatus.ACTIVE
    [c] = changes.for_run(1)
    assert c["kind"] == "merge" and "合并了记忆" in changes.describe(c)


@pytest.mark.parametrize(
    "a,b",
    [
        ("项目截止日期是11月20日", "项目截止日期是11月21日"),
        ("允许直接发给供应商", "不允许直接发给供应商"),
        ("报价单发给 alice@x.com", "报价单发给 bob@x.com"),
        ("给王总的周报每周五发三份", "给王总的周报每周五发两份"),
    ],
)
def test_similar_but_different_is_never_auto_merged(env, a, b):
    from megent.memory.relate import near_same
    from megent.weekly.tidy import safe_to_auto_merge

    tidy, changes, memory, notes, draft_of, conn = env
    assert near_same(a, b) or a.startswith("报价单")
    assert not safe_to_auto_merge(a, b)
    x, y = make(memory, draft_of, a), make(memory, draft_of, b)
    assert tidy.merge_near_same(1, "personal", iso(7)) == 0
    assert memory.get(x).status is RecordStatus.ACTIVE
    assert memory.get(y).status is RecordStatus.ACTIVE
    assert conn.execute("SELECT kind FROM weekly_cards").fetchone()[0] == "same_meaning"


def test_undo_merge_and_stale(env):
    tidy, changes, memory, notes, draft_of, conn = env
    old = make(memory, draft_of, "给审计回邮件要编号列出所需材料")
    new = make(memory, draft_of, "给审计回邮件，要编号列出所需材料。")
    tidy.merge_near_same(1, "personal", iso(7))
    [c] = changes.for_run(1)
    assert changes.undo(c["id"]) == "undone"
    assert memory.get(new).status is RecordStatus.ACTIVE
    assert len(memory.get(old).sources) == 1
    assert changes.undo(c["id"]) == "already"


def test_same_text_different_scope_not_auto_merged(env):
    tidy, changes, memory, notes, draft_of, conn = env
    text = "回邮件要编号列出所需材料"
    x = memory.create("req-audit", draft_of(text, drawer="personal", context="给审计回邮件")).record_id
    y = memory.create("req-client", draft_of(text, drawer="personal", context="给客户回邮件")).record_id
    assert tidy.merge_near_same(1, "personal", iso(7)) == 0
    assert memory.get(x).status is RecordStatus.ACTIVE
    assert memory.get(y).status is RecordStatus.ACTIVE
    assert conn.execute("SELECT kind FROM weekly_cards").fetchone()[0] == "same_meaning"
    assert "适用范围" in json.loads(conn.execute("SELECT data FROM weekly_cards").fetchone()[0])["finding"]


def test_undo_never_restores_note_you_deleted_or_voided(env):
    tidy, changes, memory, notes, draft_of, conn = env
    for i, content in ((1, "审计材料要编号列出"), (2, "审计材料要编号列出。")):
        conn.execute(
            "INSERT INTO work_notes (id, drawer, topic, content, basis, task_id, status, version, last_used_at,"
            " created_at, updated_at) VALUES (?, 'personal', '审计', ?, '[]', 't', 'active', 1, ?, ?, ?)",
            (f"n_{i:012x}", content, iso(1), iso(10 - i), iso(10 - i)),
        )
    tidy.tidy_notes(1, "personal", iso())
    [c] = [c for c in changes.for_run(1) if c["kind"] == "note_merge"]
    v = conn.execute("SELECT version FROM work_notes WHERE id='n_000000000001'").fetchone()[0]
    notes.void("n_000000000001")
    assert conn.execute("SELECT version FROM work_notes WHERE id='n_000000000001'").fetchone()[0] == v + 1
    assert changes.undo(c["id"]) == "stale"
    notes.delete("n_000000000001")
    assert changes.undo(c["id"]) == "stale"
    row = conn.execute("SELECT status, content FROM work_notes WHERE id='n_000000000001'").fetchone()
    assert row == ("deleted", "")


def test_old_notes_retired_and_near_full_trimmed(env):
    tidy, changes, memory, notes, draft_of, conn = env

    def note(i: int, used_days_ago: int, topic: str = "审计", content: str | None = None) -> None:
        conn.execute(
            "INSERT INTO work_notes (id, drawer, topic, content, basis, task_id, status, version, last_used_at,"
            " created_at, updated_at) VALUES (?, 'personal', ?, ?, '[]', 't', 'active', 1, ?, ?, ?)",
            (f"n_{i:012x}", topic, content or f"第 {i} 条：门道 {i}", iso(used_days_ago), iso(200), iso(200)),
        )

    note(1, 100)
    for i in range(2, 140):
        note(i, 10, topic=f"主题{i}")
    n = tidy.tidy_notes(1, "personal", iso())
    left = conn.execute("SELECT count(*) FROM work_notes WHERE drawer='personal' AND status='active'").fetchone()[0]
    assert left == 135 and n == 139 - 135
    assert conn.execute("SELECT status FROM work_notes WHERE id='n_000000000001'").fetchone()[0] == "retired"


def test_duplicate_notes_merged_into_older(env):
    tidy, changes, memory, notes, draft_of, conn = env
    for i, (content, days) in enumerate(
        [
            ("审计底稿的模板有隐藏列，转换前先取消隐藏", 30),
            ("审计底稿的模板有隐藏列；转换前先取消隐藏。", 3),
        ]
    ):
        conn.execute(
            "INSERT INTO work_notes (id, drawer, topic, content, basis, task_id, status, version, last_used_at,"
            " created_at, updated_at) VALUES (?, 'personal', '审计底稿', ?, '[]', 't', 'active', 1, ?, ?, ?)",
            (f"n_00000000000{i}", content, iso(1), iso(days), iso(days)),
        )
    tidy.tidy_notes(1, "personal", iso())
    rows = dict(conn.execute("SELECT id, status FROM work_notes"))
    assert rows == {"n_000000000000": "active", "n_000000000001": "void"}
    assert conn.execute("SELECT content FROM work_notes WHERE id='n_000000000000'").fetchone()[0].endswith("。")


def test_merged_note_is_forgotten_with_either_source_task(env, tasks, history):
    tidy, changes, memory, notes, draft_of, conn = env
    from megent.drawers import Drawer
    from megent.history.store import EntryKind

    t_old = tasks.create(history.new_session("a"), "早", "client", drawer=Drawer.PERSONAL)
    t_new = tasks.create(history.new_session("b"), "晚", "client", drawer=Drawer.PERSONAL)
    for i, (tid, content) in enumerate(((t_old.id, "审计材料要编号列出"), (t_new.id, "审计材料要编号列出。"))):
        conn.execute(
            "INSERT INTO work_notes (id, drawer, topic, content, basis, task_id, status, version, last_used_at,"
            " created_at, updated_at) VALUES (?, 'personal', '审计', ?, '[]', ?, 'active', 1, ?, ?, ?)",
            (f"n_{i:012x}", content, tid, iso(1), iso(10 - i), iso(10 - i)),
        )
        conn.execute(
            "INSERT INTO note_events (note_id, kind, task_id, at) VALUES (?, 'written', ?, ?)",
            (f"n_{i:012x}", tid, iso(10 - i)),
        )
    tidy.tidy_notes(1, "personal", iso())
    assert conn.execute("SELECT status FROM work_notes WHERE id='n_000000000000'").fetchone()[0] == "active"
    eid = history.append(t_new.session_id, EntryKind.USER_MESSAGE, {"text": "x"}, role="user")
    notes.drop_for_entries([eid])
    assert conn.execute("SELECT status FROM work_notes WHERE id='n_000000000000'").fetchone()[0] == "deleted"


async def test_note_with_deleted_basis_disabled(env):
    tidy, changes, memory, notes, draft_of, conn = env
    conn.execute(
        "INSERT INTO work_notes (id, drawer, topic, content, basis, task_id, status, version, last_used_at,"
        " created_at, updated_at) VALUES ('n_00000000000a', 'personal', 'x', '门道', '[999999]', 't', 'active',"
        " 1, ?, ?, ?)",
        (iso(1), iso(1), iso(1)),
    )
    assert await tidy.fix_refs(1, "personal") >= 1
    assert conn.execute("SELECT status FROM work_notes WHERE id='n_00000000000a'").fetchone()[0] == "void"


def test_forgotten_record_never_comes_back(env):
    tidy, changes, memory, notes, draft_of, conn = env
    old = make(memory, draft_of, "发月报时统一附上目录索引")
    dup = make(memory, draft_of, "发月报时，统一附上目录索引。")
    memory.erase("erase-dup", dup, "jc_forgot")

    assert tidy.merge_near_same(1, "personal", iso(7)) == 0
    assert memory.get(dup).status is RecordStatus.DELETED
    assert all(r.id != dup for r in memory.find(drawers=["personal"], statuses=[RecordStatus.ACTIVE]))
    assert changes.for_run(1) == []


def test_tidy_leaves_user_notes_alone(env):
    """用户写的或改过的经验：不合并、不退役（near-full 也只修剪它自己记的）。"""
    tidy, changes, memory, notes, draft_of, conn = env
    for i, (content, author, days) in enumerate(
        [
            ("审计底稿的模板有隐藏列，转换前先取消隐藏", "user", 30),
            ("审计底稿的模板有隐藏列；转换前先取消隐藏。", "agent", 3),
            ("很久没用过的用户经验", "user", 30),
        ]
    ):
        conn.execute(
            "INSERT INTO work_notes (id, drawer, topic, content, basis, task_id, status, version, last_used_at,"
            " created_at, updated_at, author) VALUES (?, 'personal', ?, ?, '[]', NULL, 'active', 1, ?, ?, ?, ?)",
            (f"n_00000000000{i}", "审计底稿" if i < 2 else "冷门", content, iso(200 if i == 2 else 1),
             iso(days), iso(days), author),
        )
    tidy.tidy_notes(1, "personal", iso())
    rows = dict(conn.execute("SELECT id, status FROM work_notes"))
    assert rows == {"n_000000000000": "active", "n_000000000001": "active", "n_000000000002": "active"}
    assert conn.execute("SELECT content FROM work_notes WHERE id='n_000000000000'").fetchone()[0].endswith("隐藏")
