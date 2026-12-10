import pathlib
import re

import pytest

from megent.drawers import Drawer
from megent.habits.apply import HabitApplier
from megent.habits.cards import HabitCards
from megent.habits.observe import HabitObserver
from megent.habits.profile import TaskProfiler
from megent.harness.calls import ToolCallLog
from megent.harness.summary import TaskSummaries
from megent.history.search import HistorySearch, entry_search_text
from megent.history.store import EntryKind
from megent.materials.store import Segment
from megent.memory.asklist import AskList, AskPicker
from megent.memory.index import IndexWorker
from megent.memory.sketch import Sketch
from megent.memory.store import Draft, RecordStatus, RecordType, SourceRef, SourceRole
from megent.notes.store import NoteStore
from megent.personas import DEFAULT_PERSONA
from megent.tasks.store import TaskState
from tests.fakes import FakeBg

WANG = "pe_0000000a"


def test_history_search_by_persona(conn, tasks, history):
    hs = HistorySearch(conn)
    worker = IndexWorker(conn, history_text=lambda eid: entry_search_text(history.get(eid)))
    for tid, persona in (("t_me000001", DEFAULT_PERSONA), ("t_wang0001", WANG)):
        sid = history.new_session(tid)
        tasks.create(sid, "x", "client", task_id=tid, drawer=Drawer.PERSONAL)
        conn.execute("UPDATE tasks SET persona_id=? WHERE id=?", (persona, tid))
        eid = history.append(sid, EntryKind.USER_MESSAGE, {"text": "季度报价单"}, role="user", channel="client")
        assert hs.entry_persona(eid) == persona
    worker.run_once()
    mine = hs.search(["报价单"], "personal")
    wang = hs.search(["报价单"], "personal", persona=WANG)
    assert {h.task_id for h in mine} == {"t_me000001"}
    assert {h.task_id for h in wang} == {"t_wang0001"}


def test_materials_by_persona(conn, materials):
    worker = IndexWorker(conn, chunk_text=lambda cid: (c.text if (c := materials.chunk(cid)) else None))
    m_me = materials.add(
        rel_path="工作/报价.docx",
        source_no=1,
        drawer="work",
        author_class="user",
        kind="docx",
        fingerprint="fp_me",
        size=10,
        meta={},
        segments=[Segment(loc="p1", role="body", text="季度报价单模板", author="user")],
        persona=DEFAULT_PERSONA,
    )
    m_wang = materials.add(
        rel_path="工作/报价.docx",
        source_no=1,
        drawer="work",
        author_class="user",
        kind="docx",
        fingerprint="fp_wang",
        size=10,
        meta={},
        segments=[Segment(loc="p1", role="body", text="季度报价单模板", author="user")],
        persona=WANG,
    )
    worker.run_once()
    assert {h.material_id for h in materials.search(["报价单"], "work")} == {m_me.material_id}
    assert {h.material_id for h in materials.search(["报价单"], "work", persona=WANG)} == {m_wang.material_id}
    assert materials.get(m_me.material_id).status == "active"
    assert materials.get(m_wang.material_id).persona_id == WANG


def test_notes_by_persona(conn, tasks, history, redactor, index):
    calls = ToolCallLog(conn)
    notes = NoteStore(conn, redactor, calls)
    nids = {}
    for tid, persona in (("t_note_me", DEFAULT_PERSONA), ("t_note_wang", WANG)):
        sid = history.new_session(tid)
        tasks.create(sid, "x", "client", task_id=tid, drawer=Drawer.WORK)
        conn.execute("UPDATE tasks SET persona_id=? WHERE id=?", (persona, tid))
        cid = calls.record(tid, 1, "c1", "Bash", {"cmd": "ls"}, "ok")
        n = notes.write(tid, "work", "报价目录", "季度报价单放在 shared 目录", [cid])
        nids[persona] = n.id
        assert n.persona_id == persona
    index.run_once()
    assert [n.id for n in notes.search("work", ["报价"], 10, 2000)] == [nids[DEFAULT_PERSONA]]
    assert [n.id for n in notes.search("work", ["报价"], 10, 2000, persona=WANG)] == [nids[WANG]]
    assert [n.id for n in notes.search_readonly("work", ["报价"], 10)] == [nids[DEFAULT_PERSONA]]
    assert [n.id for n in notes.search_readonly("work", ["报价"], 10, persona=WANG)] == [nids[WANG]]
    assert [n.id for n in notes.list("work")] == [nids[DEFAULT_PERSONA]]
    assert [n.id for n in notes.list("work", persona=WANG)] == [nids[WANG]]


async def test_sketch_by_persona(conn, memory, draft_of):
    r_me = memory.create("sk1", draft_of(content="我是默认人格的偏好", drawer="work", persona_id=DEFAULT_PERSONA)).record_id
    r_wang = memory.create("sk2", draft_of(content="小王喜欢简短邮件", drawer="work", persona_id=WANG)).record_id
    bg = FakeBg([
        {"lines": [{"segment": "work", "text": "默认人格的速写", "record_ids": [r_me]}]},
        {"lines": [{"segment": "work", "text": "小王的速写", "record_ids": [r_wang]}]},
    ])
    sketch = Sketch(conn, memory, bg)
    await sketch.regenerate(persona=DEFAULT_PERSONA)
    await sketch.regenerate(persona=WANG)
    assert sketch.text_for("work") == "默认人格的速写"
    assert sketch.text_for("work", persona=WANG) == "小王的速写"


def test_habits_and_blocks_by_persona(conn, memory, tasks, history, draft_of):
    applier = HabitApplier(conn, memory, history)
    r_me = memory.create("h1", draft_of(type=RecordType.HABIT, content="默认习惯", drawer="work", persona_id=DEFAULT_PERSONA)).record_id
    r_wang = memory.create("h2", draft_of(type=RecordType.HABIT, content="小王习惯", drawer="work", persona_id=WANG)).record_id
    for rid, persona in ((r_me, DEFAULT_PERSONA), (r_wang, WANG)):
        conn.execute(
            "INSERT INTO habits (record_id, drawer, task_type, audience, purpose, language, aspect, evidence, created_at, persona_id) "
            "VALUES (?, 'work', 'email', 'all', 'other', 'zh', 'tone', 3, '2026-11-01T00:00:00Z', ?)",
            (rid, persona),
        )
    sid = history.new_session("t_hb")
    tasks.create(sid, "x", "client", task_id="t_hb", drawer=Drawer.WORK)
    conn.execute(
        "INSERT INTO task_profiles (task_id, task_type, purpose, language, template_version, created_at) "
        "VALUES ('t_hb', 'email', 'other', 'zh', 'v1', '2026-11-01T00:00:00Z')"
    )
    assert [r.id for r in applier.matching("t_hb", "work")] == [r_me]
    assert [r.id for r in applier.matching("t_hb", "work", persona=WANG)] == [r_wang]


def test_asklist_by_persona(conn, memory):
    asklist = AskList(conn)
    picker = AskPicker(conn, memory, asklist)
    a_me = asklist.add(block="speaking", drawer="work", origin="guess", seed="默认线索", persona=DEFAULT_PERSONA)
    a_wang = asklist.add(block="speaking", drawer="work", origin="guess", seed="小王线索", persona=WANG)
    assert [i.id for i in asklist.open_items()] == [a_me]
    assert [i.id for i in asklist.open_items(persona=WANG)] == [a_wang]
    assert [i.id for i in picker.candidates()] == [a_me]
    assert [i.id for i in picker.candidates(persona=WANG)] == [a_wang]
    assert picker.ensure_empty_items(persona=WANG) > 0
    assert [i.id for i in asklist.open_items()] == [a_me]


async def test_task_summaries_by_persona(conn, tasks, history):
    bg = FakeBg([
        {"done": "默认完成了报价", "stopped_at": "无", "open_points": "无", "source_entry_ids": []},
        {"done": "小王完成了报价", "stopped_at": "无", "open_points": "无", "source_entry_ids": []},
    ])
    for tid, persona in (("t_sum_me", DEFAULT_PERSONA), ("t_sum_wang", WANG)):
        sid = history.new_session(tid)
        tasks.create(sid, f"任务-{persona}", "client", task_id=tid, drawer=Drawer.WORK, project="projA",
                     prompt_version="stage5-2")
        conn.execute("UPDATE tasks SET persona_id=? WHERE id=?", (persona, tid))
        history.append(sid, EntryKind.USER_MESSAGE, {"text": "做报价"}, role="user", channel="client")
        tasks.transition(tid, TaskState.RUNNING, "go")
        tasks.transition(tid, TaskState.DONE, "ok")
    summaries = TaskSummaries(conn, tasks, history, bg)
    assert await summaries.run_once() == 1
    assert await summaries.run_once() == 1
    assert summaries.latest("work", project="projA")["task_id"] == "t_sum_me"
    assert summaries.latest("work", project="projA", persona=WANG)["task_id"] == "t_sum_wang"


TABLES = (
    "memory_records",
    "work_notes",
    "materials",
    "habits",
    "habit_observations",
    "habit_blocks",
    "ask_items",
    "sketch_lines",
    "task_summaries",
)

ALLOWED = {
    # 按主键 / 外键 / 单记录引用精确查询，或系统级遗忘/索引/全量清理
    "src/megent/control/commands.py:FROM memory_records WHERE type=": "全局清空习惯命令（覆盖全部习惯）",
    "src/megent/distill/pipeline.py:FROM materials WHERE status=": "子查询只按 run_id 已有的 import_files.material_id 同步 held_out 状态",
    "src/megent/exam/holdout.py:FROM materials WHERE fingerprint=m.fingerprint": "同指纹材料留出校验（按主查询外层过滤）",
    "src/megent/habits/cards.py:FROM habit_observations WHERE support_only=0": "按 persona_id 分组后再逐组出卡",
    "src/megent/habits/observe.py:FROM habit_observations WHERE source=": "按单条 entry_id 查是否已观察（entry 属于单个任务/人格）",
    "src/megent/habits/observe.py:FROM habit_observations WHERE {predicate}": "按任务/记录遗忘清理观察",
    "src/megent/harness/summary.py:FROM task_summaries s WHERE": "按被忘掉的 entry_id 或单条 task_id 检查/清理关联摘要",
    "src/megent/materials/store.py:FROM materials WHERE fingerprint=?": "按指纹查所有相同文件（留出/遗忘用）",
    "src/megent/memory/forget.py:": "遗忘模块按指定对象跨人格彻底擦除",
    "src/megent/memory/index.py:": "FTS 全文索引维护覆盖所有记录和笔记",
    "src/megent/memory/sketch.py:FROM sketch_lines WHERE EXISTS": "drop_record 按唯一 record_id 删引用它的速写行",
    "src/megent/memory/store.py:FROM memory_records WHERE seq IN ({ph})": "FTS 命中后按 seq 批量取回，由 Recall 按 persona 过滤",
    "src/megent/memory/store.py:FROM memory_records WHERE": "find/scan_contains 在多行 SQL 里已带 persona_id IN (...)",
    "src/megent/memory/store.py:FROM memory_records WHERE supersedes=?": "按唯一 record_id 沿版本链查找",
    "src/megent/memory/store.py:FROM memory_records r WHERE EXISTS": "按唯一 entry_id / material_id 查引用记录（遗忘用）",
    "src/megent/notes/store.py:FROM work_notes AS w WHERE w.status<>": "drop_for_entries 按被忘掉的 entry_id 删笔记",
    "src/megent/skills/export.py:FROM habit_observations WHERE occasion=?": "按单次任务链 occasion 查观察（同一任务链同一人格）",
    "src/megent/skills/scrub.py:FROM memory_records WHERE drawer IN (?,": "技能包导出脱敏故意扫描全部人格的私密词条，避免任何人格的实体外泄",
    "src/megent/weekly/forget.py:": "按 tidy_changes.target 主键检查笔记是否已删",
}


def test_every_persona_table_query_filters_persona():
    bad = []
    for f in sorted(pathlib.Path("src/megent").rglob("*.py")):
        text = f.read_text(encoding="utf-8")
        for m in re.finditer(r'FROM\s+(%s)\b[^"\']*WHERE[^"\']*' % "|".join(TABLES), text):
            stmt = " ".join(m.group(0).split())
            if "persona_id" in stmt or "id=?" in stmt.replace(" ", "") or "id IN" in stmt:
                continue
            if not any(k in f"{f}:{stmt}" for k in ALLOWED):
                bad.append(f"{f}: {stmt[:100]}")
    assert bad == []
