import asyncio

from agentscope.formatter import AnthropicChatFormatter, OpenAIChatFormatter
from agentscope.message import TextBlock, ToolCallBlock, ToolResultBlock
from megent.history.rebuild import DANGLING_RESULT, rebuild, split_incoming
from megent.history.store import EntryKind as K

def _sess(history):
    return history.new_session("t1")

def _assert_openai_tool_pairing(formatted: list[dict]) -> None:
    pending: set[str] = set()
    for m in formatted:
        role = m["role"]
        if role == "tool":
            assert m["tool_call_id"] in pending, f"orphan tool result: {m}"
            pending.remove(m["tool_call_id"])
            continue
        assert not pending, f"unanswered tool calls before {role}: {pending}"
        if role == "assistant" and m.get("tool_calls"):
            pending = {tc["id"] for tc in m["tool_calls"]}
    assert not pending, f"trailing unanswered tool calls: {pending}"

def test_dangling_tool_call_gets_error_result(history):
    s = _sess(history)
    history.append(s, K.USER_MESSAGE, {"text": "读 a"}, role="user", channel="client")
    history.append(s, K.MODEL_TOOL_CALL, {"name": "Read", "input": '{"file_path": "a"}'}, role="assistant",
                   as_msg_id="r1", as_block_id="c1")
    history.append(s, K.MODEL_TOOL_CALL, {"name": "Bash", "input": '{"command": "ls"}'}, role="assistant",
                   as_msg_id="r1", as_block_id="c2")
    history.append(s, K.TOOL_RESULT, {"name": "Read", "output": "内容", "state": "success"}, role="tool",
                   as_msg_id="r1", as_block_id="c1")
    ctx = rebuild(history, s).context
    blocks = ctx[-1].content
    results = {b.id: b for b in blocks if isinstance(b, ToolResultBlock)}
    assert results["c1"].output == "内容"
    assert results["c2"].output == DANGLING_RESULT and results["c2"].state == "error"
    assert [e.kind for e in history.path_to_root(s)].count(K.TOOL_RESULT) == 1   # 没写回历史

def test_dangling_tool_call_in_earlier_round_inserted_before_next_round(history):
    """同一 as_msg_id 内多轮工具调用：前一轮缺结果时，占位结果必须紧跟前一轮，不能拖到最后。"""
    s = _sess(history)
    history.append(s, K.USER_MESSAGE, {"text": "查一下"}, role="user", channel="client")
    # 第 1 轮：c1（例如未注册工具）没落库 TOOL_RESULT，c2 正常执行
    history.append(s, K.MODEL_TOOL_CALL, {"name": "MailSearch", "input": "{}"}, role="assistant",
                   as_msg_id="r1", as_block_id="c1")
    history.append(s, K.MODEL_TOOL_CALL, {"name": "Bash", "input": '{"command": "pwd"}'}, role="assistant",
                   as_msg_id="r1", as_block_id="c2")
    history.append(s, K.TOOL_RESULT, {"name": "Bash", "output": "/tmp", "state": "success"}, role="tool",
                   as_msg_id="r1", as_block_id="c2")
    # 第 2 轮：同一 as_msg_id，继续调工具
    history.append(s, K.MODEL_TOOL_CALL, {"name": "Glob", "input": '{"pattern": "*"}'}, role="assistant",
                   as_msg_id="r1", as_block_id="c3")
    history.append(s, K.TOOL_RESULT, {"name": "Glob", "output": "a.txt", "state": "success"}, role="tool",
                   as_msg_id="r1", as_block_id="c3")

    ctx = rebuild(history, s).context
    blocks = ctx[-1].content
    seq = [(type(b).__name__, getattr(b, "id", None)) for b in blocks]
    assert seq == [
        ("ToolCallBlock", "c1"),
        ("ToolCallBlock", "c2"),
        ("ToolResultBlock", "c2"),
        ("ToolResultBlock", "c1"),
        ("ToolCallBlock", "c3"),
        ("ToolResultBlock", "c3"),
    ]
    assert blocks[3].output == DANGLING_RESULT and blocks[3].state == "error"

    openai_msgs = asyncio.run(OpenAIChatFormatter().format(ctx))
    _assert_openai_tool_pairing(openai_msgs)
    anthropic_msgs = asyncio.run(AnthropicChatFormatter().format(ctx))
    assert any(
        b.get("type") == "tool_result" and b.get("tool_use_id") == "c1"
        for m in anthropic_msgs if m["role"] == "user" for b in m["content"]
    )

def test_dangling_tool_call_before_model_text_is_closed_first(history):
    s = _sess(history)
    history.append(s, K.USER_MESSAGE, {"text": "查一下"}, role="user", channel="client")
    history.append(s, K.MODEL_TOOL_CALL, {"name": "MailSearch", "input": "{}"}, role="assistant",
                   as_msg_id="r1", as_block_id="c1")
    history.append(s, K.MODEL_TEXT, {"text": "换个办法"}, role="assistant",
                   as_msg_id="r1", as_block_id="0")
    ctx = rebuild(history, s).context
    blocks = ctx[-1].content
    assert [type(b) for b in blocks] == [ToolCallBlock, ToolResultBlock, TextBlock]
    assert blocks[1].id == "c1" and blocks[1].output == DANGLING_RESULT
    _assert_openai_tool_pairing(asyncio.run(OpenAIChatFormatter().format(ctx)))

def test_orphan_tool_result_is_dropped(history):
    """压缩或截断导致 TOOL_RESULT 前面没有对应的 MODEL_TOOL_CALL 时，必须跳过。"""
    s = _sess(history)
    history.append(s, K.USER_MESSAGE, {"text": "开始"}, role="user", channel="client")
    call_id = history.append(s, K.MODEL_TOOL_CALL, {"name": "Bash", "input": "{}"}, role="assistant",
                             as_msg_id="r1", as_block_id="c1")
    res_id = history.append(s, K.TOOL_RESULT, {"name": "Bash", "output": "ok", "state": "success"}, role="tool",
                            as_msg_id="r1", as_block_id="c1")
    history.append(s, K.MODEL_TEXT, {"text": "继续"}, role="assistant", as_msg_id="r1", as_block_id="0")
    # 压缩从 res_id 开始保留，导致 c1 的调用被裁掉、只剩孤立结果
    history.append(s, K.COMPACTION, {"summary": "摘要", "keep_from": res_id}, role="system")
    assert call_id < res_id

    ctx = rebuild(history, s).context
    assert len(ctx) == 1
    assert [type(b) for b in ctx[0].content] == [TextBlock]
    _assert_openai_tool_pairing(asyncio.run(OpenAIChatFormatter().format(ctx)))

def test_split_incoming_only_takes_trailing_user_message(history):
    s = _sess(history)
    history.append(s, K.USER_MESSAGE, {"text": "做 x"}, role="user", channel="client")
    ctx, inc = split_incoming(rebuild(history, s).context)
    assert ctx == [] and inc.get_text_content() == "做 x"
    history.append(s, K.MODEL_TEXT, {"text": "好"}, role="assistant", as_msg_id="r1", as_block_id="0")
    history.append(s, K.SYSTEM_NOTE, {"text": "恢复说明"}, role="system")
    ctx, inc = split_incoming(rebuild(history, s).context)
    assert inc is None and len(ctx) == 3
