# tests/memory/test_askpicker.py
from datetime import datetime, timedelta, timezone
import pytest
from megent.drawers import Drawer
from megent.memory.asklist import AskList, AskPicker, LATER_DAYS
from megent.memory.store import RecordStatus, SourceRef, SourceRole
from megent.tasks.store import new_task_id

NOW = datetime(2026, 11, 12, tzinfo=timezone.utc)

@pytest.fixture
def pk(conn, memory):
    clock = {"t": NOW}
    al = AskList(conn)
    return AskPicker(conn, memory, al, clock=lambda: clock["t"]), al, clock

def test_emptiness_counts_active_only(pk, memory, draft_of):
    p, _, _ = pk
    assert p.emptiness("identity") == 1.0
    memory.create("r1", draft_of(block="identity", sub_item="identity.org"))
    memory.create("r2", draft_of(block="identity", sub_item="identity.study", status=RecordStatus.GUESS))
    assert p.emptiness("identity") == 0.75

def test_importance_from_recent_tasks(pk, tasks, history):
    p, _, _ = pk
    for d in (Drawer.WORK, Drawer.WORK, Drawer.WORK, Drawer.PERSONAL):
        tid = new_task_id(); tasks.create(history.new_session(tid), "x", "client", drawer=d, task_id=tid)
    assert p.importance("work") == 1.75 and p.importance("personal") == 1.25 and p.importance("both") == 1.75

def test_ranking_prefers_empty_blocks_of_busy_drawer(pk, tasks, history):
    p, al, _ = pk
    tid = new_task_id(); tasks.create(history.new_session(tid), "x", "client", drawer=Drawer.WORK, task_id=tid)
    a = al.add(block="people", drawer="work", origin="empty", seed="上级：还不知道", sub_item="people.boss")
    b = al.add(block="life", drawer="personal", origin="empty", seed="兴趣", sub_item="life.hobbies")
    c = al.add(block="speaking", drawer="both", origin="disputed", seed="周报长短", record_id="m_1")
    ids = [i.id for i in p.candidates()]
    assert ids[0] == c and a in ids and b not in ids            # life 没开头：不问

def test_skipped_never_again_later_after_14_days(pk, history):
    p, al, clock = pk
    s = history.new_session("cm_1", kind="copy_me")
    x = al.add(block="people", drawer="work", origin="empty", seed="上级")
    y = al.add(block="projects", drawer="work", origin="empty", seed="截止")
    qx = p.record_question(x, s, 1, "你的上级是谁？")
    qy = p.record_question(y, s, 2, "审计回复哪天截止？")
    p.answer(qx, "skipped"); p.answer(qy, "later")
    assert p.candidates() == []
    clock["t"] = NOW + timedelta(days=LATER_DAYS, minutes=1)
    assert [i.id for i in p.candidates()] == [y]

def test_life_block_asked_once_you_started_it(pk, memory, draft_of):
    p, al, _ = pk
    b = al.add(block="life", drawer="personal", origin="empty", seed="兴趣")
    assert p.candidates() == []
    memory.create("r1", draft_of(content="Alex 周末跑步", block="life", drawer="personal"))   # 来源是你的消息
    assert [i.id for i in p.candidates()] == [b]

def test_similar_questions_only_among_answered(pk, history):
    p, al, _ = pk
    s = history.new_session("cm_1", kind="copy_me")
    q1 = p.record_question(al.add(block="speaking", drawer="both", origin="empty", seed="s"), s, 1,
                           "供应商第三次催你签字，你一般怎么回？")
    assert p.similar_questions("供应商催签字的时候怎么回") == []           # 还没答：不算问过
    p.answer(q1, "answered")
    assert [q.id for q in p.similar_questions("供应商催签字的时候怎么回")] == [q1]

def test_ensure_empty_items_once(pk):
    p, al, _ = pk
    n = p.ensure_empty_items()
    assert n == 42 and p.ensure_empty_items() == 0
    life = [i for i in al.open_items() if i.block == "life"][0]
    assert life.drawer == "personal" and life.origin == "empty"
