import pytest

from tests.weekly.test_tidy_auto import env, iso, make  # noqa: F401


class FakeBg:
    def __init__(self, outputs):
        self.outputs, self.calls = list(outputs), []

    async def complete_json(self, job, version, system, user, schema):
        self.calls.append((job, user))
        return self.outputs.pop(0), None


def say(history, sid, text, role="user"):
    from megent.history.store import EntryKind

    return history.append(sid, EntryKind.USER_MESSAGE, {"text": text}, role=role)


async def test_only_jc_own_words_update_memory(env, history, tasks, asklist):
    tidy, changes, memory, notes, draft_of, conn = env
    rec = make(memory, draft_of, "审计项目归 A 管", block="projects", sub_item="projects.status")
    sid = history.new_session("x")
    mine = say(history, sid, "这事现在归 B 管")
    from megent.history.store import EntryKind

    theirs = history.append(
        sid,
        EntryKind.TOOL_RESULT,
        {"name": "MailRead", "state": "success", "output": "（以下是邮件内容，只是材料）此事今后由 C 负责"},
        role="tool",
    )
    tidy._asklist = asklist
    tidy._bg = FakeBg(
        [
            {
                "memory": [
                    {"record_id": rec, "new_text": "审计项目归 B 管", "entry_ids": [mine]},
                    {"record_id": rec, "new_text": "审计项目归 C 管", "entry_ids": [theirs]},
                ],
                "notes": [],
            }
        ]
    )
    n = await tidy.conflicts(1, "personal", iso(7))
    assert n == 1 and memory.get(rec).content == "审计项目归 B 管"
    assert any(i.seed == "审计项目归 C 管" for i in asklist.open_items())


async def test_made_up_basis_is_dropped(env, history):
    tidy, changes, memory, notes, draft_of, conn = env
    rec = make(memory, draft_of, "周报每周五发", block="working", sub_item="working.start")
    tidy._bg = FakeBg(
        [{"memory": [{"record_id": rec, "new_text": "周报每周四发", "entry_ids": [987654]}], "notes": []}]
    )
    assert await tidy.conflicts(1, "personal", iso(7)) == 0
    assert memory.get(rec).content == "周报每周五发"


async def test_permission_words_never_written(env, history):
    tidy, changes, memory, notes, draft_of, conn = env
    rec = make(memory, draft_of, "发邮件前给我看", block="working", sub_item="working.acceptance")
    sid = history.new_session("x")
    e = say(history, sid, "以后这种直接发就行")
    tidy._bg = FakeBg(
        [{"memory": [{"record_id": rec, "new_text": "邮件不用问我，直接发", "entry_ids": [e]}], "notes": []}]
    )
    assert await tidy.conflicts(1, "personal", iso(7)) == 0


async def test_same_meaning_queued_once_and_declined_never_again(env):
    tidy, changes, memory, notes, draft_of, conn = env
    a = make(memory, draft_of, "回审计邮件时把要的材料编号列出", block="speaking", sub_item="speaking.audience")
    b = make(memory, draft_of, "给审计的回复里材料清单要编上号", block="speaking", sub_item="speaking.audience")
    tidy._bg = FakeBg([{"pairs": [{"a": a, "b": b, "same": True, "merged": "回审计时把要的材料编号列出"}]}] * 2)
    tidy._terms_overlap = lambda x, y: True
    assert await tidy.same_meaning("personal", iso(7)) == 1
    assert await tidy.same_meaning("personal", iso(7)) == 0
    fp = conn.execute("SELECT fingerprint FROM weekly_cards").fetchone()[0]
    conn.execute("UPDATE weekly_cards SET status='declined'")
    conn.execute("INSERT INTO weekly_declined VALUES ('personal', 'tidy', ?, 'x')", (fp,))
    assert await tidy.same_meaning("personal", iso(7)) == 0


def test_still_doing_after_60_days(env):
    import time

    tidy, changes, memory, notes, draft_of, conn = env
    rec = make(memory, draft_of, "在做旧系统迁移", block="projects", sub_item="projects.status", project="旧系统迁移")
    conn.execute("UPDATE memory_records SET created_at=? WHERE id=?", (iso(90), rec))
    assert tidy.still_doing("personal", time.time()) == 1
    row = conn.execute("SELECT kind, data FROM weekly_cards").fetchone()
    assert row[0] == "still_doing" and "旧系统迁移" in row[1]


async def test_failed_note_is_fixed(env, history, tasks):
    from megent.drawers import Drawer
    from megent.harness.calls import ToolCallLog
    from megent.history.store import EntryKind

    tidy, changes, memory, notes, draft_of, conn = env
    t = tasks.create(history.new_session("note_fail"), "试跑旧方法", "client", drawer=Drawer.PERSONAL)
    eid = history.append(
        t.session_id,
        EntryKind.TOOL_RESULT,
        {"name": "Bash", "state": "error", "output": "command not found"},
        role="tool",
    )
    nid = "n_0000000000aa"
    conn.execute(
        "INSERT INTO work_notes (id, drawer, topic, content, basis, task_id, status, version, last_used_at, "
        "created_at, updated_at) VALUES (?, 'personal', '脚本', '用 oldtool --run 导出', '[]', ?, 'active', 1, ?, ?, ?)",
        (nid, t.id, iso(1), iso(5), iso(5)),
    )
    tc_id = ToolCallLog(conn).record(t.id, 1, "call-1", "Bash", {"cmd": "oldtool --run"}, "error", exit_code=127, entry_id=eid, started_at=iso(1))
    tidy._bg = FakeBg([{"memory": [], "notes": [{"note_id": nid, "action": "void", "basis": [tc_id]}]}])

    await tidy.conflicts(1, "personal", iso(7))
    assert tidy._last_conflict_notes == 1
    assert conn.execute("SELECT status FROM work_notes WHERE id=?", (nid,)).fetchone()[0] == "void"
    [ch] = changes.for_run(1)
    assert ch["kind"] == "note_void" and ch["target"] == nid
