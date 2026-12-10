# tests/agent/test_proxies.py
from agentscope.message import Msg, TextBlock, ToolCallBlock, DataBlock, Base64Source
from megent.rpc.protocol import encode
from megent.wire import REQUEST_MAX_BYTES
from agentscope.model import ChatResponse
from agentscope.tool import ToolChunk
from megent.agent_runner.proxies import GatewayChatModel, GatewayTool, CallIdMiddleware, AllowAllPermissions, NoAutoCompaction, CURRENT_CALL_ID
from megent.tools.registry import ToolSpec
from megent.wire import chat_response_to_dict, tool_chunk_to_dict
from tests.fakes import FakeRpc

LEASE = {"task_id": "t_1", "generation": 1, "token": "tok"}
SPEC = ToolSpec("Read", "read a file", {"type": "object", "properties": {"file_path": {"type": "string"}}})

async def test_gateway_chat_model_roundtrip():
    rpc = FakeRpc()
    rpc.reply("model.call", chat_response_to_dict(ChatResponse(
        content=[ToolCallBlock(id="c1", name="Read", input='{"file_path": "a"}')], is_last=True)))
    m = GatewayChatModel(rpc, LEASE, 200_000, "anthropic"); m.reply_key = "r1"
    res = await m(messages=[Msg(name="user", role="user", content=[TextBlock(text="hi")])])
    assert res.content[0].type == "tool_call"
    sent = rpc.last("model.call")
    assert sent["reply_key"] == "r1" and sent["lease"] == LEASE and sent["messages"][0]["role"] == "user"
    assert m.credential.model_dump().get("api_key") is None

async def test_gateway_tool_forwards_call_with_call_id():
    rpc = FakeRpc(); rpc.reply("tool.invoke", tool_chunk_to_dict(ToolChunk(content=[TextBlock(text="ok")], is_last=True)))
    tool = GatewayTool(rpc, LEASE, SPEC); tool.reply_key = "r1"
    CURRENT_CALL_ID.set("c9")
    chunk = await tool.call(file_path="a.txt")
    sent = rpc.last("tool.invoke")
    assert sent == {"lease": LEASE, "reply_key": "r1", "tool_name": "Read", "call_id": "c9", "args": {"file_path": "a.txt"}}
    assert chunk.content[0].text == "ok"

async def test_call_id_middleware_sets_var():
    seen = []
    async def next_handler(**kw):
        seen.append(CURRENT_CALL_ID.get()); yield "x"
    out = [x async for x in CallIdMiddleware().on_acting(None, {"tool_call": ToolCallBlock(id="c7", name="Read", input="{}")}, next_handler)]
    assert out == ["x"] and seen == ["c7"]

async def test_builtin_compaction_is_switched_off():
    called = []
    async def next_handler(**kw): called.append(1)
    await NoAutoCompaction().on_compress_context(None, {"context_config": None, "instructions": None}, next_handler)
    assert called == []                                   # 不往下走，AgentScope 自己的压缩不会做

async def test_permissions_always_allow():
    d = await AllowAllPermissions().on_check_permission(None, {}, None)
    assert d.behavior.name == "ALLOW"

async def test_model_call_and_count_tokens_stay_within_budget():
    rpc = FakeRpc()
    rpc.reply("model.call", chat_response_to_dict(ChatResponse(content=[TextBlock(text="ok")], is_last=True)))
    rpc.reply("model.count_tokens", 10)
    def img(i):
        return Msg(name="user", role="user", content=[DataBlock(
            source=Base64Source(data="A" * (6 * 1024 * 1024), media_type="image/png"), name=f"p{i}.png")])
    msgs = [img(i) for i in (1, 2, 3)]
    m = GatewayChatModel(rpc, LEASE, 200_000, "anthropic")
    await m(messages=msgs); await m.count_tokens(msgs, None)
    for method in ("model.call", "model.count_tokens"):
        sent = rpc.last(method)
        assert len(encode(sent)) <= REQUEST_MAX_BYTES
        assert [x["content"][0]["type"] for x in sent["messages"]] == ["text", "text", "data"]
    assert all(b.type == "data" for x in msgs for b in x.content)     # agent 自己的上下文不动，只改发出去的那份
