# tests/tools/test_gateway.py
import pytest
from agentscope.message import ToolResultState
from megent.tools.gateway import ToolGateway
from megent.history.store import EntryKind, TOOL_RESULT_MAX_CHARS
from megent.hostrun.backend import SandboxUnavailable
from megent.tasks.store import TaskState, StaleLease
from tests.fakes import FakeRegistry, FakeTool, FakeSandbox

@pytest.fixture
def env(history, tasks):
    s = history.new_session("t"); t = tasks.create(s, "x", "client")
    tasks.transition(t.id, TaskState.RUNNING, "start")
    reg = FakeRegistry(); sandboxes = {t.id: FakeSandbox()}
    gw = ToolGateway(tasks, history, reg, lambda tid: sandboxes.get(tid))
    return gw, reg, tasks.issue_lease(t.id), tasks.config(t.id), sandboxes, t

async def test_stale_lease_rejected(env, tasks):
    gw, reg, lease, cfg, _, t = env
    tasks.invalidate(t.id)
    with pytest.raises(StaleLease):
        await gw.invoke(lease, cfg, "r1", "Read", "c1", {"file_path": "a"})
    assert reg.made == []

def recorded_error(history, cfg, call_id="c1"):
    """失败的调用也要在对话历史里留一条 TOOL_RESULT（state=error），as_block_id 是调用 id。"""
    e = history.path_to_root(cfg.session_id)[-1]
    return e.kind is EntryKind.TOOL_RESULT and e.as_block_id == call_id and e.content["state"] == "error"

async def test_tool_not_open(env, history):
    gw, reg, lease, cfg, _, _ = env
    cfg.open_groups.clear()
    chunk = await gw.invoke(lease, cfg, "r1", "Read", "c1", {"file_path": "a"})
    assert chunk.state == ToolResultState.ERROR and "Read" in chunk.content[0].text and reg.made == []
    assert recorded_error(history, cfg)

async def test_bad_args_explained(env, history):
    gw, reg, lease, cfg, _, _ = env
    chunk = await gw.invoke(lease, cfg, "r1", "Read", "c1", {"nope": 1})
    assert chunk.state == ToolResultState.ERROR and "file_path" in chunk.content[0].text and reg.made == []
    assert recorded_error(history, cfg)

async def test_no_sandbox_never_runs(env, history):
    gw, reg, lease, cfg, sandboxes, t = env
    sandboxes.clear()
    chunk = await gw.invoke(lease, cfg, "r1", "Bash", "c1", {"file_path": "x"})
    assert chunk.state == ToolResultState.ERROR and reg.made == []
    assert recorded_error(history, cfg)

async def test_sandbox_unavailable_during_run(env, history):
    gw, reg, lease, cfg, _, _ = env
    reg.tool = FakeTool(raise_exc=SandboxUnavailable("gone"))
    chunk = await gw.invoke(lease, cfg, "r1", "Read", "c1", {"file_path": "a"})
    assert chunk.state == ToolResultState.ERROR
    assert recorded_error(history, cfg)

async def test_tool_exception_recorded(env, history):
    gw, reg, lease, cfg, _, _ = env
    reg.tool = FakeTool(raise_exc=ValueError("boom"))
    chunk = await gw.invoke(lease, cfg, "r1", "Read", "c1", {"file_path": "a"})
    assert chunk.state == ToolResultState.ERROR and "ValueError" in chunk.content[0].text
    assert recorded_error(history, cfg)

async def test_result_returned_to_agent_is_redacted(env, history):
    gw, reg, lease, cfg, _, _ = env
    key = "sk-ant-api03-" + "q" * 40
    reg.tool = FakeTool(text=f"ANTHROPIC_API_KEY={key}")
    chunk = await gw.invoke(lease, cfg, "r1", "Read", "c1", {"file_path": "/workspace/.env"})
    assert key not in chunk.content[0].text and "[已脱敏:anthropic]" in chunk.content[0].text
    assert key not in history.path_to_root(cfg.session_id)[-1].content["output"]

async def test_result_recorded_with_call_id(env, history):
    gw, reg, lease, cfg, _, _ = env
    reg.tool = FakeTool(text="内容")
    chunk = await gw.invoke(lease, cfg, "r1", "Read", "c1", {"file_path": "a"})
    e = history.path_to_root(cfg.session_id)[-1]
    assert e.kind is EntryKind.TOOL_RESULT and e.as_block_id == "c1" and e.as_msg_id == "r1"
    assert e.content == {"name": "Read", "output": "内容", "state": "success"}
    assert chunk.content[0].text == "内容"

async def test_binary_output_truncated_for_model(env, history):
    gw, reg, lease, cfg, _, _ = env
    reg.tool = FakeTool(text=(b"\x00\xff" * 2_000_000).decode("latin-1"))
    chunk = await gw.invoke(lease, cfg, "r1", "Bash", "c1", {"file_path": "x"})
    text = chunk.content[0].text
    assert len(text) < TOOL_RESULT_MAX_CHARS + 200 and "4000000" in text
    assert history.path_to_root(cfg.session_id)[-1].content["truncated_from"] == 4_000_000

async def test_oversized_tool_result_becomes_error_not_a_dead_connection(env, history):
    from agentscope.message import DataBlock, Base64Source
    from megent.tools.gateway import TOOL_RESPONSE_MAX_BYTES
    gw, reg, lease, cfg, _, _ = env
    big = DataBlock(source=Base64Source(data="A" * (TOOL_RESPONSE_MAX_BYTES + 1), media_type="image/png"), name="x.png")
    reg.tool = FakeTool(text="", blocks=[big])
    chunk = await gw.invoke(lease, cfg, "r1", "Read", "c1", {"file_path": "/workspace/x.png"})
    assert chunk.state.value == "error" and all(b.type == "text" for b in chunk.content)
    assert "结果太大" in chunk.content[0].text

async def test_oversized_result_recorded_as_the_same_error(env, history):
    """历史和 agent 收到的一致：重建上下文时不能出现一个模型没见过的"成功"。"""
    from agentscope.message import DataBlock, Base64Source
    from megent.tools.gateway import TOOL_RESPONSE_MAX_BYTES
    gw, reg, lease, cfg, _, _ = env
    big = DataBlock(source=Base64Source(data="A" * (TOOL_RESPONSE_MAX_BYTES + 1), media_type="image/png"), name="x.png")
    reg.tool = FakeTool(text="", blocks=[big])
    chunk = await gw.invoke(lease, cfg, "r1", "Read", "c1", {"file_path": "/workspace/x.png"})
    e = history.path_to_root(cfg.session_id)[-1]
    assert e.kind is EntryKind.TOOL_RESULT and e.as_block_id == "c1"
    assert e.content["state"] == "error" and e.content["output"] == chunk.content[0].text
    assert "结果太大" in e.content["output"]

async def test_stop_during_execution_drops_result(env, history, tasks):
    gw, reg, lease, cfg, _, t = env
    class StopMidway(FakeTool):
        async def __call__(self, **kw):
            tasks.invalidate(t.id); return await super().__call__(**kw)
    reg.tool = StopMidway()
    with pytest.raises(StaleLease):
        await gw.invoke(lease, cfg, "r1", "Read", "c1", {"file_path": "a"})
    assert history.count(cfg.session_id) == 0
