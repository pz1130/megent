import json
import pytest
from agentscope.message import Msg, TextBlock
from megent.agent_runner.__main__ import EXIT_OK, EXIT_PARKED, run
from megent.rpc.protocol import PARKED, RpcError
from megent.wire import chat_response_to_dict, msg_to_dict
from agentscope.model import ChatResponse
from tests.fakes import FakeRpc

def boot(incoming="hi"):
    return {"agent_socket": "x", "hello_token": "h", "lease": {"task_id": "t", "generation": 1, "token": "k"},
            "system_prompt": "s", "summary": "", "context": [],
            "incoming": msg_to_dict(Msg(name="user", role="user", content=[TextBlock(text=incoming)])) if incoming else None,
            "tools": [], "context_size": 100000, "formatter": "openai"}

def resp(text):
    return chat_response_to_dict(ChatResponse(content=[TextBlock(text=text)], is_last=True))

async def test_inputs_from_before_reasoning_reach_the_model():
    rpc = FakeRpc()
    rpc.reply("agent.hello", {"task_id": "t"})
    rpc.reply("model.count_tokens", 10)
    rpc.replies["task.before_reasoning"] = [
        {"inputs": [{"entry_id": 7, "text": "插话：改短一点", "files": []}], "notes": ["快到上限了"]}]
    rpc.reply("model.call", resp("好的"))
    rpc.reply("task.reply_ended", {"action": "exit"})
    assert await run(boot(), rpc_factory=lambda path: _ready(rpc)) == EXIT_OK
    sent = rpc.last("model.call")["messages"]
    assert [m["role"] for m in sent if "插话：改短一点" in json.dumps(m, ensure_ascii=False)] == ["user"]
    texts = json.dumps(sent, ensure_ascii=False)
    assert "插话：改短一点" in texts and "快到上限了" in texts

async def test_again_appends_and_replies_with_none():
    rpc = FakeRpc()
    rpc.reply("agent.hello", {"task_id": "t"})
    rpc.reply("model.count_tokens", 10)
    rpc.reply("task.before_reasoning", {"inputs": [], "notes": []})
    rpc.replies["model.call"] = [resp("第一遍"), resp("第二遍")]
    rpc.replies["task.reply_ended"] = [{"action": "again", "inputs": [], "notes": ["请用 Deliver 交付"]},
                                       {"action": "exit"}]
    assert await run(boot(), rpc_factory=lambda path: _ready(rpc)) == EXIT_OK
    second = json.dumps(rpc.all("model.call")[1]["messages"], ensure_ascii=False)
    assert "请用 Deliver 交付" in second and "第一遍" in second
    assert [c["final_text"] for c in rpc.all("task.reply_ended")] == ["第一遍", "第二遍"]

async def test_parked_exits_with_parked_code():
    rpc = FakeRpc()
    rpc.reply("agent.hello", {"task_id": "t"})
    rpc.reply("model.count_tokens", 10)
    rpc.replies["task.before_reasoning"] = [RpcError(PARKED, "paused")]
    assert await run(boot(), rpc_factory=lambda path: _ready(rpc)) == EXIT_PARKED

async def test_incoming_none_continues_from_context():
    rpc = FakeRpc()
    rpc.reply("agent.hello", {"task_id": "t"})
    rpc.reply("model.count_tokens", 10)
    rpc.reply("task.before_reasoning", {"inputs": [], "notes": []})
    rpc.reply("model.call", resp("接着做完了"))
    rpc.reply("task.reply_ended", {"action": "exit"})
    b = boot(incoming=None)
    b["context"] = [msg_to_dict(Msg(name="user", role="user", content=[TextBlock(text="原来的话")]))]
    assert await run(b, rpc_factory=lambda path: _ready(rpc)) == EXIT_OK

async def _ready(rpc):
    return rpc
