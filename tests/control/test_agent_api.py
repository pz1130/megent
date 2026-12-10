# tests/control/test_agent_api.py
import pytest
from megent.rpc.server import Principal
from megent.rpc.protocol import RpcError, UNAUTHORIZED
from megent.tasks.store import TaskState
from megent.wire import lease_to_dict

async def test_principal_task_mismatch_rejected(stack, tasks):
    t = await stack.submit("x"); tasks.transition(t.id, TaskState.RUNNING, "start")
    lease = tasks.issue_lease(t.id)
    p = Principal(kind="agent", pid=1, task_id="t_other")
    with pytest.raises(RpcError) as ei:
        await stack.api.handlers()["tool.invoke"](p, {"lease": lease_to_dict(lease), "reply_key": "r",
                                                      "tool_name": "Read", "call_id": "c", "args": {"file_path": "a"}})
    assert ei.value.code == UNAUTHORIZED

async def test_agent_supplied_groups_and_session_ignored(stack, tasks, monkeypatch):
    t = await stack.submit("x"); tasks.transition(t.id, TaskState.RUNNING, "start")
    lease = tasks.issue_lease(t.id); seen = {}
    async def fake_invoke(lease, cfg, reply_key, tool_name, call_id, args):
        seen["groups"], seen["session"] = list(cfg.open_groups), cfg.session_id
        from agentscope.tool import ToolChunk
        from agentscope.message import TextBlock
        return ToolChunk(content=[TextBlock(text="ok")], is_last=True)
    monkeypatch.setattr(stack.api.tool_gw, "invoke", fake_invoke)
    p = Principal(kind="agent", pid=1, task_id=t.id)
    await stack.api.handlers()["tool.invoke"](p, {"lease": lease_to_dict(lease), "reply_key": "r", "tool_name": "Read",
                                                  "call_id": "c", "args": {"file_path": "a"},
                                                  "open_groups": ["everything"], "session_id": "s_evil"})
    from megent.harness.turns import task_groups
    own = task_groups(stack.settings, stack.tasks.get(t.id).prompt_version, str(stack.tasks.get(t.id).drawer))
    assert own != ["everything"]
    assert seen == {"groups": own, "session": t.session_id}   # 任务自己的组，不是 agent 传来的

async def test_count_tokens_failure_reason_is_kept(stack, tasks, monkeypatch):
    """第十八轮审阅：数 token 时就发现钥匙串锁着，Alex 要看到真正的原因。"""
    from megent.models.gateway import ModelFatal
    t = await stack.submit("x"); tasks.transition(t.id, TaskState.RUNNING, "start")
    lease = tasks.issue_lease(t.id)
    async def locked(*a, **kw):
        raise ModelFatal(cause="keychain_locked", text_key="health.keychain_locked", params={})
    monkeypatch.setattr(stack.api.model_gw, "count_tokens", locked)
    p = Principal(kind="agent", pid=1, task_id=t.id)
    with pytest.raises(RpcError):
        await stack.api.handlers()["model.count_tokens"](p, {"lease": lease_to_dict(lease), "messages": [], "tools": None})
    assert stack.api.failure_reason(t.id) == ("health.keychain_locked", {})
