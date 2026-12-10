import json
import re
import pytest
from megent.drawers import Drawer
from megent.history.search import HistorySearch, entry_search_text
from megent.history.store import EntryKind
from megent.memory.index import IndexWorker
from megent.memory.recall import Recall, Scope, RECALL_CALLS_PER_TASK, RECALL_TOKENS, est_tokens
from megent.memory.store import RecordStatus, RecordType
from megent.tasks.store import new_task_id

@pytest.fixture
def world(conn, memory, materials, history, tasks, draft_of, add_material):
    worker = IndexWorker(conn, history_text=lambda e: entry_search_text(history.get(e)),
                         chunk_text=lambda c: (x.text if (x := materials.chunk(c)) else None))
    rc = Recall(conn, memory, HistorySearch(conn), materials, history,
                sketch_text=lambda d: {"work": "速写-银行段", "personal": "速写-个人段"}[d])
    def task(drawer, text):
        tid = new_task_id(); s = history.new_session(tid)
        tasks.create(s, "x", "client", drawer=drawer, task_id=tid)
        history.append(s, EntryKind.USER_MESSAGE, {"text": text, "files": []}, role="user", channel="client")
        return tid
    return rc, worker, task

def test_bank_task_cannot_see_personal_anywhere(world, memory, draft_of, add_material):
    rc, worker, task = world
    memory.create("r1", draft_of(content="周末带孩子去科技馆的周报", drawer="personal", block="life"))
    add_material(text="个人周报模板", rel_path="个人/周报.md", drawer="personal", fp="fpp")
    task(Drawer.PERSONAL, "个人周报怎么写")
    bank_tid = task(Drawer.WORK, "开始")
    worker.run_once()
    bank = Scope(bank_tid, "work")
    for out in (rc.search_memory(bank, ["周报"]), rc.search_history(bank, ["周报"]),
                rc.search_materials(bank, ["周报"])):
        assert "科技馆" not in out and "个人周报" not in out
    pers = Scope(None, "personal")
    assert "科技馆" in rc.search_memory(pers, ["周报"])

def test_both_records_visible_to_both_drawers(world, memory, draft_of):
    rc, worker, _ = world
    memory.create("r1", draft_of(content="邮件里要的东西编号列出", drawer="both", block="speaking"))
    worker.run_once()
    assert "编号列出" in rc.search_memory(Scope("t1", "work"), ["编号"])
    assert "编号列出" in rc.search_memory(Scope("t2", "personal"), ["编号"])

def test_guess_and_disputed_marked_superseded_never(world, memory, draft_of):
    rc, worker, _ = world
    memory.create("r1", draft_of(content="周报猜的说法", status=RecordStatus.GUESS))
    memory.create("r2", draft_of(content="周报有争议的说法", status=RecordStatus.DISPUTED))
    x = memory.create("r3", draft_of(content="周报旧说法")).record_id
    memory.set_status("r4", x, 1, RecordStatus.SUPERSEDED, "t")
    worker.run_once()
    out = rc.search_memory(Scope("t", "work"), ["周报"])
    assert "猜的说法" in out and "（猜的）" in out
    assert "有争议的说法" in out and "（有争议）" in out
    assert "旧说法" not in out

def test_expired_not_returned(world, memory, draft_of):
    rc, worker, _ = world
    memory.create("r1", draft_of(content="周报 11 月 6 日前交", valid_to="2020-11-06"))
    worker.run_once()
    assert "11 月 6 日" not in rc.search_memory(Scope("t", "work"), ["周报"])

def test_already_in_context_one_line(world, memory, draft_of):
    rc, worker, _ = world
    rid = memory.create("r1", draft_of()).record_id
    worker.run_once()
    first = rc.search_memory(Scope("t1", "work"), ["周报"])
    second = rc.search_memory(Scope("t1", "work"), ["周报"])
    assert "分点列出" in first and second.strip() == f"记忆 #{rid} 已在上文"

def test_budget_five_items(world, memory, draft_of):
    rc, worker, _ = world
    for i in range(8):
        memory.create(f"r{i}", draft_of(content=f"周报规矩第 {i} 条：" + "要点" * 10))
    worker.run_once()
    out = rc.search_memory(Scope("t", "work"), ["周报"])
    assert out.count("[记忆 ") == 5 and "还有 3 条" in out

def test_call_limit(world, memory, draft_of):
    rc, worker, _ = world
    for _ in range(RECALL_CALLS_PER_TASK):
        rc.search_memory(Scope("t", "work"), ["周报"])
    assert rc.calls_left("t") == 0
    assert "用完" in rc.search_memory(Scope("t", "work"), ["周报"])

def test_recall_log_ids_only(world, memory, draft_of, conn):
    rc, worker, _ = world
    rid = memory.create("r1", draft_of()).record_id
    worker.run_once()
    rc.search_memory(Scope("t", "work"), ["周报"])
    origin, hits = conn.execute("SELECT origin, hits FROM recall_log").fetchone()
    assert origin == "SearchMemory"
    assert json.loads(hits) == [{"id": rid, "rank": 1, "stage": "injected", "reason": "ok"}]
    assert "周报" not in hits

def test_single_char_memory_scan_history_none(world, memory, draft_of):
    rc, worker, task = world
    memory.create("r1", draft_of(content="王总要周报"))
    tid = task(Drawer.WORK, "王总")
    worker.run_once()
    assert "王总要周报" in rc.search_memory(Scope(tid, "work"), ["王"])
    assert "没有找到" in rc.search_history(Scope(tid, "work"), ["王"])

def test_fetch_history_other_drawer_invalid_and_deleted(world, history, conn):
    rc, worker, task = world
    p = task(Drawer.PERSONAL, "私人的话")
    eid = conn.execute("SELECT max(id) FROM entries").fetchone()[0]
    assert "无效" in rc.fetch_history(Scope("t", "work"), eid)
    history.delete(eid)
    assert "已删除" in rc.fetch_history(Scope(p, "personal"), eid)


def test_fetch_history_pages_a_long_first_entry_within_budget(world, history, tasks):
    recall, _, task = world
    tid = task(Drawer.WORK, "start")
    session = tasks.get(tid).session_id
    body = "甲乙😀A" * 4500
    eid = history.append(session, EntryKind.TOOL_RESULT, {"output": body}, role="tool")
    scope = Scope(tid, "work")
    collected = []
    offset = 0
    for _ in range(RECALL_CALLS_PER_TASK):
        page = recall.fetch_history(scope, eid, offset=offset)
        assert est_tokens(page) <= RECALL_TOKENS
        collected.append(page.split("] ", 1)[1].split(" —— 历史原话", 1)[0])
        continuation = re.search(r"offset=(\d+)", page)
        if continuation is None:
            break
        previous, offset = offset, int(continuation[1])
        assert offset > previous
    assert "".join(collected) == body

def test_layer1_both_prefs_capped_and_sketch_by_drawer(world, memory, draft_of, conn):
    rc, _, _ = world
    for i in range(25):
        memory.create(f"r{i}", draft_of(content=f"通用偏好 {i}", drawer="both", block="speaking"))
    memory.create("rx", draft_of(content="银行专用偏好", drawer="work"))
    l1 = rc.layer1(Scope("t", "work"))
    assert len(l1.prefs) == 20 and all(p.drawer == "both" for p in l1.prefs)
    assert "速写-银行段" in l1.text and "速写-个人段" not in l1.text
    assert conn.execute("SELECT layer, origin FROM recall_log").fetchone() == ("1", "system_prompt")
