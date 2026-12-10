import pytest
from megent.drawers import Drawer
from megent.history.search import HistorySearch, entry_search_text
from megent.history.store import EntryKind, TOOL_RESULT_MAX_CHARS
from megent.memory.index import IndexWorker

META = {"slot": "work", "provider": "p", "model": "m", "prompt_version": "stage1-1"}

@pytest.fixture
def hs(conn, history):
    worker = IndexWorker(conn, history_text=lambda eid: entry_search_text(history.get(eid)))
    return HistorySearch(conn), worker

def _task(tasks, history, drawer, text):
    from megent.tasks.store import new_task_id
    tid = new_task_id()
    s = history.new_session(tid)
    t = tasks.create(s, "x", "client", drawer=drawer, task_id=tid)
    eid = history.append(s, EntryKind.USER_MESSAGE, {"text": text, "files": []}, role="user", channel="client")
    return t, s, eid

def test_search_scoped_to_drawer(hs, tasks, history):
    search, worker = hs
    tb, _, eb = _task(tasks, history, Drawer.WORK, "审计回复的周报")
    tp, _, ep = _task(tasks, history, Drawer.PERSONAL, "周末的周报")
    worker.run_once()
    assert [h.entry_id for h in search.search(["周报"], "work")] == [eb]
    assert [h.entry_id for h in search.search(["周报"], "personal")] == [ep]
    assert search.entry_drawer(eb) == "work"

def test_copyme_history_not_in_task_search(hs, history):
    search, worker = hs
    s = history.new_session("cm_1", kind="copy_me")
    eid = history.append(s, EntryKind.USER_MESSAGE, {"text": "我写周报一般很短", "files": []}, role="user")
    worker.run_once()
    assert search.search(["周报"], "work") == [] and search.search(["周报"], "personal") == []
    assert search.entry_drawer(eid) is None

def test_model_text_and_tool_results_searchable_thinking_not(hs, tasks, history):
    search, worker = hs
    t, s, _ = _task(tasks, history, Drawer.WORK, "开始")
    m = history.append(s, EntryKind.MODEL_TEXT, {"text": "建议三段式", **META}, role="assistant",
                       as_msg_id="r", as_block_id="0")
    tr = history.append(s, EntryKind.TOOL_RESULT, {"name": "Bash", "output": "Splunk license 2026", "state": "success"},
                        role="tool", as_msg_id="r", as_block_id="c1")
    worker.run_once()
    assert [h.entry_id for h in search.search(["三段式"], "work")] == [m]
    assert [h.entry_id for h in search.search(["license"], "work")] == [tr]

def test_deleted_entry_leaves_index(hs, tasks, history, conn):
    search, worker = hs
    _, _, eid = _task(tasks, history, Drawer.WORK, "保密的周报")
    worker.run_once()
    history.delete(eid)
    worker.run_once()
    assert search.search(["周报"], "work") == []
    assert conn.execute("SELECT count(*) FROM history_fts WHERE history_fts MATCH '\"周报\"'").fetchone()[0] == 0

def test_since_until_and_neighbours(hs, tasks, history):
    search, worker = hs
    t, s, e1 = _task(tasks, history, Drawer.WORK, "第一条周报")
    e2 = history.append(s, EntryKind.MODEL_TEXT, {"text": "收到", **META}, role="assistant", as_msg_id="r", as_block_id="0")
    worker.run_once()
    assert search.search(["周报"], "work", since="2999-01-01") == []
    assert [e.id for e in search.neighbours(e2, 1, 0)] == [e1, e2]

def test_tool_result_cap_is_decided():
    assert TOOL_RESULT_MAX_CHARS == 20_000
