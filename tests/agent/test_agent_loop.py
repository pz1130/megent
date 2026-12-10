# tests/agent/test_agent_loop.py
# 在本进程里跑 runner 的 run()，对面是一个真的 RpcServer，模型和工具按脚本回答。
import asyncio
import pytest
from agentscope.message import Msg, TextBlock, ToolCallBlock
from agentscope.model import ChatResponse
from agentscope.tool import ToolChunk
from megent.agent_runner.__main__ import run, EXIT_OK, EXIT_STALE
from megent.rpc.server import RpcServer, Principal
from megent.rpc.protocol import RpcError, STALE_LEASE
from megent.wire import chat_response_to_dict, tool_chunk_to_dict, msg_to_dict, REQUEST_MAX_BYTES
from megent.tools.registry import ToolSpec
from megent.rpc.protocol import encode
from agentscope.message import DataBlock, Base64Source
import json

class Allow:
    async def authorize(self, peer): return Principal(kind="agent", pid=peer.pid)

LEASE = {"task_id": "t_1", "generation": 1, "token": "lease-tok"}

def bootstrap(sock):
    return {"hello_token": "hello-tok", "lease": LEASE, "agent_socket": str(sock),
            "system_prompt": "你是测试用的 agent。", "summary": "", "context": [],
            "incoming": msg_to_dict(Msg(name="user", role="user", content=[TextBlock(text="读一下 a.txt")])),
            "tools": [ToolSpec("Read", "read", {"type": "object", "properties": {"file_path": {"type": "string"}},
                                                "required": ["file_path"]}).to_dict()],
            "context_size": 100_000, "formatter": "openai"}

async def test_agent_loop_through_gateway(tmp_path):
    calls, finished, hellos = [], {}, []
    replies = [
        ChatResponse(content=[ToolCallBlock(id="c1", name="Read", input='{"file_path": "a.txt"}')], is_last=True),
        ChatResponse(content=[TextBlock(text="读完了：内容")], is_last=True),
    ]
    async def hello(p, params):
        hellos.append(params); return {"task_id": "t_1"}
    async def model_call(p, params):
        calls.append(params); return chat_response_to_dict(replies.pop(0))
    async def count(p, params): return 10
    async def tool_invoke(p, params):
        assert params["call_id"] == "c1" and params["args"] == {"file_path": "a.txt"}
        assert params["lease"] == LEASE
        return tool_chunk_to_dict(ToolChunk(content=[TextBlock(text="内容")], is_last=True))
    async def before(p, params): return {"inputs": [], "notes": []}
    async def finish(p, params):
        finished.update(params); return {"action": "exit"}
    handlers = {"agent.hello": hello, "model.call": model_call, "model.count_tokens": count,
                "tool.invoke": tool_invoke, "task.reply_ended": finish, "task.before_reasoning": before}
    srv = RpcServer(tmp_path / "a.sock", handlers, Allow(), {"agent": frozenset(handlers)}); await srv.start()
    code = await asyncio.wait_for(run(bootstrap(srv.socket_path)), 30)
    await srv.close()
    assert code == EXIT_OK
    assert finished["final_text"] == "读完了：内容"
    second_msgs = calls[1]["messages"]
    assert any(b.get("type") == "tool_result" for m in second_msgs for b in m["content"])
    assert calls[0]["reply_key"] == calls[1]["reply_key"] == finished["reply_key"]
    # 两个令牌各走各的：hello 只带 hello_token，之后每次调用带的是完整的租约
    assert hellos == [{"hello_token": "hello-tok"}]
    assert all(c["lease"] == LEASE for c in calls) and finished["lease"] == LEASE

async def test_stale_lease_exits_4(tmp_path):
    async def hello(p, params): return {"task_id": "t_1"}
    async def model_call(p, params): raise RpcError(STALE_LEASE, "stale")
    async def before(p, params): return {"inputs": [], "notes": []}
    handlers = {"agent.hello": hello, "model.call": model_call, "task.before_reasoning": before}
    srv = RpcServer(tmp_path / "b.sock", handlers, Allow(), {"agent": frozenset(handlers)}); await srv.start()
    assert await asyncio.wait_for(run(bootstrap(srv.socket_path)), 30) == EXIT_STALE
    await srv.close()

async def test_three_images_in_a_row_then_answer(tmp_path):
    """第十二轮审阅：每张图都合规，但每次模型调用都带着完整上下文，第四次请求累计到 18 MiB，
    超过本机接口一行 16 MiB，连接被断、任务退出。"""
    img = "A" * (6 * 1024 * 1024)                       # 一张约 4.5 MiB 的图片 base64 后的长度
    replies = [ChatResponse(content=[ToolCallBlock(id=f"c{i}", name="Read", input=json.dumps({"file_path": f"p{i}.png"}))],
                            is_last=True) for i in (1, 2, 3)]
    replies.append(ChatResponse(content=[TextBlock(text="三张图都看了")], is_last=True))
    calls, sizes, finished = [], [], {}
    async def hello(p, params): return {"task_id": "t_1"}
    async def model_call(p, params):
        calls.append(params); sizes.append(len(encode(params))); return chat_response_to_dict(replies.pop(0))
    async def count(p, params):
        sizes.append(len(encode(params))); return 10
    async def tool_invoke(p, params):
        return tool_chunk_to_dict(ToolChunk(content=[DataBlock(
            source=Base64Source(data=img, media_type="image/png"), name=params["args"]["file_path"])], is_last=True))
    async def before(p, params): return {"inputs": [], "notes": []}
    async def finish(p, params):
        finished.update(params); return {"action": "exit"}
    handlers = {"agent.hello": hello, "model.call": model_call, "model.count_tokens": count,
                "tool.invoke": tool_invoke, "task.reply_ended": finish, "task.before_reasoning": before}
    srv = RpcServer(tmp_path / "c.sock", handlers, Allow(), {"agent": frozenset(handlers)}); await srv.start()
    code = await asyncio.wait_for(run(bootstrap(srv.socket_path)), 60)
    await srv.close()
    assert code == EXIT_OK and finished["final_text"] == "三张图都看了"
    assert len(calls) == 4 and max(sizes) <= REQUEST_MAX_BYTES
    outs = [o for m in calls[-1]["messages"] for b in m["content"] if b.get("type") == "tool_result" for o in b["output"]]
    assert [o["type"] for o in outs] == ["text", "text", "data"] and outs[-1]["name"] == "p3.png"   # 最新那张保留
