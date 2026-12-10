import pytest
from agentscope.message import ToolResultState
from megent.drawers import Drawer
from megent.history.search import HistorySearch
from megent.memory.recall import Recall
from megent.tools.gateway import ToolGateway
from megent.tools.registry import TOOL_GROUPS, ToolRegistry
from megent.tools.service_tools import ServiceTools

@pytest.fixture
def gw(conn, memory, materials, history, tasks):
    rc = Recall(conn, memory, HistorySearch(conn), materials, history)
    svc = ServiceTools(rc)
    return ToolGateway(tasks, history, ToolRegistry(), sandbox_for=lambda tid: None, service=svc), tasks, history

def _task(tasks, history):
    from megent.tasks.store import TaskState, new_task_id
    tid = new_task_id(); s = history.new_session(tid)
    t = tasks.create(s, "x", "client", drawer=Drawer.WORK, task_id=tid, open_groups=["files_and_shell", "memory"])
    tasks.transition(t.id, TaskState.RUNNING, "start")
    return tasks.issue_lease(t.id), tasks.config(t.id)

def test_memory_group_listed():
    assert TOOL_GROUPS["memory"] == ["SearchMemory", "SearchHistory", "SearchMaterials", "Remember"]
    names = [s.name for s in ToolRegistry().specs(["files_and_shell", "memory"])]
    assert names[-4:] == ["SearchMemory", "SearchHistory", "SearchMaterials", "Remember"]

async def test_service_tool_runs_without_sandbox(gw):
    g, tasks, history = gw
    lease, cfg = _task(tasks, history)
    chunk = await g.invoke(lease, cfg, "rk", "SearchMemory", "c1", {"queries": ["周报"]})
    assert chunk.state != ToolResultState.ERROR and "没有找到" in chunk.content[0].text

async def test_drawer_in_tool_args_is_rejected(gw):
    g, tasks, history = gw
    lease, cfg = _task(tasks, history)
    chunk = await g.invoke(lease, cfg, "rk", "SearchMemory", "c1", {"queries": ["周报"], "drawer": "personal"})
    assert chunk.state == ToolResultState.ERROR and "drawer" in chunk.content[0].text

async def test_memory_tools_not_open_when_group_closed(gw):
    g, tasks, history = gw
    lease, cfg = _task(tasks, history)
    cfg = cfg.__class__(**{**cfg.__dict__, "open_groups": ["files_and_shell"]})
    chunk = await g.invoke(lease, cfg, "rk", "SearchMemory", "c1", {"queries": ["周报"]})
    assert chunk.state == ToolResultState.ERROR
