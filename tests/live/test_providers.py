"""真供应商的往返检查（第 7.4、10 节）：`uv run pytest -m live -q`。

供应商和模型从 Alex 在客户端里填的设置读（真库，只读打开），key 从真的钥匙串读；
对话历史和任务放在测试自己的临时库里，不碰真库。没配 key 的跳过并写明"跳过：没有 key"。
"""
import sqlite3

import pytest
from agentscope.message import Msg, TextBlock, ToolCallBlock

from megent.history.rebuild import rebuild
from megent.history.store import EntryKind
from megent.keychain import Keychain
from megent.models.catalog import Slot
from megent.models.gateway import ModelGateway
from megent.paths import Paths
from megent.settings import Settings
from megent.tasks.store import TaskState

ECHO = {"type": "function", "function": {
    "name": "echo", "description": "Echo the given text back.",
    "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}}


def _live_selected(config) -> bool:
    expr = config.getoption("markexpr") or ""
    return "live" in expr and "not live" not in expr


def _configured() -> list:
    """(provider 配置, 模型名) 的参数列表；读不到设置时给一个跳过的占位。"""
    try:
        db = Paths.from_env().db
        if not db.exists():
            return [pytest.param(None, None, id="none", marks=pytest.mark.skip(reason="跳过：还没有设置"))]
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            real = Settings(conn)
            providers = real.get("models.providers")
            slots = [v for v in real.get("models.slots").values() if v]
        finally:
            conn.close()
    except Exception as exc:                     # 读不了真库只让这一项跳过，不让收集出错
        reason = f"跳过：读不了设置（{type(exc).__name__}）"
        return [pytest.param(None, None, id="none", marks=pytest.mark.skip(reason=reason))]
    params = []
    for p in providers:
        model = next((s["model"] for s in slots if s["provider"] == p["id"]), None)
        marks = [] if model else [pytest.mark.skip(reason="跳过：没有选这家的模型")]
        params.append(pytest.param(p, model, id=p["id"], marks=marks))
    return params or [pytest.param(None, None, id="none", marks=pytest.mark.skip(reason="跳过：没有供应商"))]


def pytest_generate_tests(metafunc):
    """只有选了 live（`-m live`）时才去读真库；平常的 `uv run pytest -q` 不碰它。"""
    if metafunc.function.__name__ != "test_round_trip_and_rebuild":
        return
    params = (_configured() if _live_selected(metafunc.config) else
              [pytest.param(None, None, id="none", marks=pytest.mark.skip(reason="跳过：没选 live"))])
    metafunc.parametrize("provider,model", params)


@pytest.mark.live
async def test_round_trip_and_rebuild(provider, model, settings, history, tasks):
    kc = Keychain()
    try:
        if await kc.get(f"model:{provider['id']}") is None:
            pytest.skip("跳过：没有 key")
        settings.set("models.providers", [provider])
        settings.set("models.slots", {"work": {"provider": provider["id"], "model": model},
                                      "background": None, "screen": None})
        gw = ModelGateway(tasks, history, settings, kc)
        s = history.new_session("t")
        t = tasks.create(s, "live", "client")
        tasks.transition(t.id, TaskState.RUNNING, "start")
        lease = tasks.issue_lease(t.id)

        # 1. 让模型调 echo
        ask = "请调用 echo 工具，参数 text 为 ping"
        history.append(s, EntryKind.USER_MESSAGE, {"text": ask, "files": []}, role="user")
        res = await gw.call(lease, Slot.WORK, s, "r1", "stage0-1",
                            [Msg(name="user", role="user", content=[TextBlock(text=ask)])], [ECHO], None)
        calls = [b for b in res.content if isinstance(b, ToolCallBlock) and b.name == "echo"]
        assert calls, [b.type for b in res.content]

        # 2. 手工记工具结果，从历史重建上下文再调一次
        for c in calls:                                  # 一次调了好几个也都要有结果，否则请求不合法
            history.append(s, EntryKind.TOOL_RESULT, {"name": "echo", "output": "ping", "state": "success"},
                           role="tool", as_msg_id="r1", as_block_id=c.id)
        res2 = await gw.call(lease, Slot.WORK, s, "r2", "stage0-1", rebuild(history, s).context, [ECHO], None)
        assert any(isinstance(b, TextBlock) and b.text.strip() for b in res2.content), \
            [b.type for b in res2.content]

        # 3. 历史里没有任何思考块，重建后再接着聊（第 7.4、10 节）
        again = "再调用一次 echo，参数 text 为 pong"
        context = rebuild(history, s).context + [Msg(name="user", role="user", content=[TextBlock(text=again)])]
        res3 = await gw.call(lease, Slot.WORK, s, "r3", "stage0-1", context, [ECHO], None)
        assert res3.content
    finally:
        await kc.aclose()
