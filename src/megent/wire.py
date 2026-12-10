"""AgentScope 对象和 JSON 互转：控制服务和 agent 进程共用（Task 17）。"""
from dataclasses import asdict
from typing import Any, Iterator

from agentscope.message import DataBlock, Msg, TextBlock, ThinkingBlock, ToolCallBlock
from agentscope.model import ChatResponse
from agentscope.model._model_response import FinishedReason
from agentscope.model._model_usage import ChatUsage
from agentscope.tool import ToolChunk

from megent.rpc.protocol import encode
from megent.tasks.store import Lease

# ---- Msg ----

def msg_to_dict(m: Msg) -> dict:
    return m.model_dump(mode="json")


def msg_from_dict(d: dict) -> Msg:
    return Msg.model_validate(d)


# ---- ChatResponse ----

_RESPONSE_BLOCKS = {"text": TextBlock, "thinking": ThinkingBlock, "tool_call": ToolCallBlock, "data": DataBlock}


def chat_response_to_dict(r: ChatResponse) -> dict:
    return {
        "id": r.id,
        "created_at": r.created_at,
        "content": [b.model_dump(mode="json") for b in r.content],
        "finished_reason": FinishedReason(r.finished_reason).value,
        "usage": dict(r.usage) if r.usage is not None else None,
        "metadata": r.metadata,
    }


def chat_response_from_dict(d: dict) -> ChatResponse:
    usage = d.get("usage")
    return ChatResponse(
        content=[_RESPONSE_BLOCKS[b["type"]].model_validate(b) for b in d["content"]],
        is_last=True,
        id=d["id"],
        created_at=d["created_at"],
        usage=ChatUsage(**usage) if usage is not None else None,
        finished_reason=FinishedReason(d["finished_reason"]),
        metadata=d.get("metadata") or {},
    )


# ---- ToolChunk ----

def tool_chunk_to_dict(c: ToolChunk) -> dict:
    return c.model_dump(mode="json")


def tool_chunk_from_dict(d: dict) -> ToolChunk:
    return ToolChunk.model_validate(d)


# ---- Lease ----

def lease_to_dict(l: Lease) -> dict:  # noqa: E741
    return asdict(l)


def lease_from_dict(d: dict) -> Lease:
    return Lease(task_id=d["task_id"], generation=d["generation"], token=d["token"])


# ---- 模型请求的预算（第十二轮审阅）----
# 每次调用模型都把完整上下文重新发一遍，图片会越积越多；和工具网关的响应上限一致，
# 给信封和工具说明留足余量，一张合规的图片（base64 后最多约 6.7 MiB）一定放得下。
REQUEST_MAX_BYTES = 12 * 1024 * 1024
IMAGE_OMITTED = "[{name} was omitted to keep the request within the size limit; read it again if you still need it]"


class RequestTooLarge(Exception):
    """图片全换成文字后请求仍超预算：不发，免得把本机连接撑断。"""


def _base64_slots(node: Any) -> Iterator[tuple[Any, Any]]:
    """按先后顺序（深度优先）找出所有 base64 数据块，给出 (所在容器, 键或下标)。"""
    if isinstance(node, dict):
        for k, v in node.items():
            if _is_base64_block(v):
                yield node, k
            else:
                yield from _base64_slots(v)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            if _is_base64_block(v):
                yield node, i
            else:
                yield from _base64_slots(v)


def _is_base64_block(v: Any) -> bool:
    return (isinstance(v, dict) and v.get("type") == "data"
            and isinstance(v.get("source"), dict) and v["source"].get("type") == "base64")


def fit_request(params: dict, max_bytes: int = REQUEST_MAX_BYTES) -> int:
    """原地把 params 压到预算以内，返回换掉了几张图片；只改发出去的那一份。"""
    if len(encode(params)) <= max_bytes:
        return 0
    replaced = 0
    # 先把位置都列出来再换：换成的文字块不是数据块，不会被再找到
    for container, key in list(_base64_slots(params.get("messages", []))):
        block = container[key]
        name = block.get("name") or block["source"].get("media_type")
        container[key] = {"type": "text", "text": IMAGE_OMITTED.format(name=name)}
        replaced += 1
        if len(encode(params)) <= max_bytes:
            return replaced
    raise RequestTooLarge(f"request is {len(encode(params))} bytes after omitting {replaced} images")
