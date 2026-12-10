import pytest
from agentscope.message import ToolResultState
from megent.harness.calls import StepGate, ToolCallLog, args_hash
from megent.harness.turns import Parked
from megent.history.store import EntryKind as K
from megent.tasks.store import TaskConfig, TaskState as S
from megent.tools.gateway import ToolGateway
from tests.fakes import FakeRegistry, FakeTool, FakeSandbox

@pytest.fixture
def gw(home, conn, tasks, history):
    reg = FakeRegistry()
    log = ToolCallLog(conn)
    sb = FakeSandbox()
    g = ToolGateway(tasks, history, reg, lambda tid: sb, calls=log, gate=StepGate(tasks))
    t = tasks.create(history.new_session("pending"), "x", "client")
    tasks.transition(t.id, S.RUNNING, "start")
    lease = tasks.issue_lease(t.id)
    cfg = tasks.config(t.id)
    return g, reg, log, t, lease, cfg

def test_args_hash_is_order_independent():
    assert args_hash({"a": 1, "b": "中"}) == args_hash({"b": "中", "a": 1})

async def test_each_call_recorded_and_number_shown(gw, history):
    g, reg, log, t, lease, cfg = gw
    reg.tool = FakeTool(text="内容")
    chunk = await g.invoke(lease, cfg, "r1", "Read", "c1", {"file_path": "/workspace/a"})
    rec = log.recent(t.id, 1)[0]
    assert rec.outcome == "ok" and rec.tool == "Read" and rec.call_id == "c1" and rec.generation == lease.generation
    assert chunk.content[0].text.startswith(f"#{rec.id} ")
    entry = history.get(rec.entry_id)
    assert entry.kind is K.TOOL_RESULT and entry.content["output"].startswith(f"#{rec.id} ")

async def test_bad_args_and_errors_recorded(gw):
    g, reg, log, t, lease, cfg = gw
    reg.tool = FakeTool(text="boom", state=ToolResultState.ERROR)
    await g.invoke(lease, cfg, "r1", "Read", "c1", {"file_path": "a"})
    await g.invoke(lease, cfg, "r1", "Read", "c2", {"nope": 1})
    await g.invoke(lease, cfg, "r1", "Deliver", "c3", {})
    assert [r.outcome for r in log.recent(t.id, 3)] == ["not_open", "bad_args", "error"]
    assert log.count(t.id) == 2

async def test_files_changed_and_produced(gw, home):
    g, reg, log, t, lease, cfg = gw
    work = home.task_dirs(t.id).work
    (work / "old.txt").write_text("1")
    class Writes(FakeTool):
        async def __call__(self, **kw):
            (work / "old.txt").write_text("22")
            (work / "new.docx").write_text("x")
            return await super().__call__(**kw)
    reg.tool = Writes(text="ok")
    await g.invoke(lease, cfg, "r1", "Write", "c1", {"file_path": "/workspace/new.docx", "content": "x"})
    rec = log.recent(t.id, 1)[0]
    assert sorted(rec.files_changed) == ["new.docx", "old.txt"] and rec.produced is True

async def test_paused_task_cannot_start_a_new_step(gw, tasks):
    g, reg, log, t, lease, cfg = gw
    reg.tool = FakeTool(text="内容")
    tasks.pause(t.id, "user", "user")
    with pytest.raises(Parked):
        await g.invoke(lease, cfg, "r1", "Read", "c1", {"file_path": "a"})
    assert reg.tool.calls == [] and log.recent(t.id, 5) == []
