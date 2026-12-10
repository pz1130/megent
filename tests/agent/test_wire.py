# tests/agent/test_wire.py
import copy, json
import pytest
from agentscope.message import (Msg, TextBlock, ThinkingBlock, ToolCallBlock, ToolResultBlock, ToolResultState,
                                DataBlock, Base64Source)
from agentscope.model import ChatResponse
from agentscope.tool import ToolChunk
from megent.rpc.protocol import encode, MAX_LINE
from megent.wire import (msg_to_dict, msg_from_dict, chat_response_to_dict, chat_response_from_dict,
                         tool_chunk_to_dict, tool_chunk_from_dict, fit_request, RequestTooLarge, REQUEST_MAX_BYTES)

def test_msg_roundtrip_with_tool_blocks():
    m = Msg(name="megent", role="assistant", content=[
        TextBlock(text="好"), ToolCallBlock(id="c1", name="Read", input='{"file_path": "a"}'),
        ToolResultBlock(id="c1", name="Read", output="内容", state=ToolResultState.SUCCESS)])
    back = msg_from_dict(msg_to_dict(m))
    assert [b.type for b in back.content] == ["text", "tool_call", "tool_result"]
    assert back.content[1].input == '{"file_path": "a"}' and back.id == m.id

def test_chat_response_roundtrip_keeps_thinking():
    r = ChatResponse(content=[ThinkingBlock(thinking="想"), TextBlock(text="说"),
                              ToolCallBlock(id="c2", name="Bash", input="{}")], is_last=True)
    back = chat_response_from_dict(chat_response_to_dict(r))
    assert [b.type for b in back.content] == ["thinking", "text", "tool_call"]
    assert back.content[0].thinking == "想" and back.id == r.id and back.is_last

def test_tool_chunk_roundtrip():
    c = ToolChunk(content=[TextBlock(text="ok")], state=ToolResultState.ERROR, is_last=True)
    back = tool_chunk_from_dict(tool_chunk_to_dict(c))
    assert back.state == ToolResultState.ERROR and back.content[0].text == "ok"

def _image(name, mib):
    return DataBlock(source=Base64Source(data="A" * int(mib * 1024 * 1024), media_type="image/png"), name=name)

def _read_turn(i, mib):
    return msg_to_dict(Msg(name="megent", role="assistant", content=[
        ToolCallBlock(id=f"c{i}", name="Read", input=json.dumps({"file_path": f"p{i}.png"})),
        ToolResultBlock(id=f"c{i}", name="Read", output=[_image(f"p{i}.png", mib)], state=ToolResultState.SUCCESS)]))

def _params(messages):
    return {"lease": {}, "reply_key": "r", "messages": messages, "tools": None, "tool_choice": None}

def test_fit_request_drops_oldest_images_first():
    params = _params([_read_turn(i, 6) for i in (1, 2, 3)])      # 三张合规图片，base64 后各约 6 MiB
    assert len(encode(params)) > MAX_LINE                         # 不处理就超过一行 16 MiB
    assert fit_request(params) == 2
    assert len(encode(params)) <= REQUEST_MAX_BYTES
    outs = [m["content"][1]["output"][0] for m in params["messages"]]
    assert [o["type"] for o in outs] == ["text", "text", "data"] and outs[2]["name"] == "p3.png"
    assert "p1.png" in outs[0]["text"] and "read it again" in outs[0]["text"]
    assert [msg_from_dict(m).content[1].type for m in params["messages"]] == ["tool_result"] * 3   # 换过以后仍是合法的 Msg

def test_fit_request_leaves_small_requests_alone():
    params = _params([_read_turn(1, 1)]); before = copy.deepcopy(params)
    assert fit_request(params) == 0 and params == before

def test_fit_request_covers_attachments_and_refuses_oversized_text():
    att = msg_to_dict(Msg(name="user", role="user", content=[TextBlock(text="看看这张"), _image("photo.png", 13)]))
    params = _params([att])
    assert fit_request(params) == 1 and params["messages"][0]["content"][1]["type"] == "text"
    with pytest.raises(RequestTooLarge):                          # 只剩文字也超：不发
        fit_request(_params([msg_to_dict(Msg(name="user", role="user", content=[TextBlock(text="x" * (13 * 1024 * 1024))]))]))
