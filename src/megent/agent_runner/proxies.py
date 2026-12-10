"""agent 进程里的代理：模型和工具都经本机接口转给控制服务（Task 17，第 7.1、7.4 节）。
agent 进程里没有任何密钥，也不直接碰沙箱。"""
from contextvars import ContextVar
from typing import Any, Literal

from agentscope.credential import CredentialBase
from agentscope.formatter import (AnthropicChatFormatter, DashScopeChatFormatter, DeepSeekChatFormatter,
                                  GeminiChatFormatter, MoonshotChatFormatter, OpenAIChatFormatter)
from agentscope.message import HintBlock, Msg, TextBlock
from agentscope.middleware import MiddlewareBase
from agentscope.model import ChatModelBase, ChatResponse
from agentscope.permission import PermissionBehavior, PermissionContext, PermissionDecision
from agentscope.tool import ToolBase, ToolChunk

from megent.history.rebuild import attachments_block
from megent.rpc.protocol import PARKED, STALE_LEASE, RpcError
from megent.tools.registry import ToolSpec
from megent.wire import chat_response_from_dict, fit_request, msg_to_dict, tool_chunk_from_dict

_GATEWAY_ENFORCES = "tiers are enforced by the MEgent tool gateway"


class EmptyCredential(CredentialBase):
    """占位凭据：真正的密钥只在控制服务里。"""
    type: Literal["megent_gateway"] = "megent_gateway"


# formatter 只在 agent 进程里用来判断这家模型能收哪些附件；真正的格式化由控制服务里的真模型做
FORMATTERS = {
    "anthropic": AnthropicChatFormatter, "anthropic_compat": AnthropicChatFormatter,
    "openai": OpenAIChatFormatter, "openai_compat": OpenAIChatFormatter, "zhipu": OpenAIChatFormatter,
    "gemini": GeminiChatFormatter, "deepseek": DeepSeekChatFormatter,
    "dashscope": DashScopeChatFormatter, "moonshot": MoonshotChatFormatter,
}


class GatewayChatModel(ChatModelBase):
    reply_key: str = ""

    def __init__(self, rpc, lease: dict, context_size: int, formatter_kind: str) -> None:
        super().__init__(credential=EmptyCredential(), model="megent-gateway",
                         parameters=GatewayChatModel.Parameters(), stream=False, max_retries=0,
                         context_size=context_size)
        self.rpc = rpc
        self.lease = lease
        # 必须设：Agent 收到用户消息时读 self.model.formatter.supported_input_media_types（_agent.py:2063）
        self.formatter = FORMATTERS[formatter_kind]()

    async def _call_api(self, model_name: str, messages: list[Msg], tools: list[dict] | None = None,
                        tool_choice: Any = None, **kwargs: Any) -> ChatResponse:
        params = {"lease": self.lease, "reply_key": self.reply_key,
                  "messages": [msg_to_dict(m) for m in messages], "tools": tools,
                  "tool_choice": _tool_choice_to_json(tool_choice)}
        fit_request(params)
        return chat_response_from_dict(await self.rpc.call("model.call", params))

    async def count_tokens(self, messages: list[Msg], tools: list[dict] | None) -> int:
        params = {"lease": self.lease, "messages": [msg_to_dict(m) for m in messages], "tools": tools}
        fit_request(params)                     # 数的就是真正要发的那一份
        try:
            return await self.rpc.call("model.count_tokens", params)
        except RpcError as e:
            # Agent 每次回复开头都先数一次（agentscope/agent/_agent.py:1566），只用来决定要不要提示上下文长度。
            # 数不成就用 AgentScope 的粗估，紧接着的 model.call 会把真正的原因报出来；
            # 租约过期照常往外抛（runner 按 EXIT_STALE 退出），断线是 ConnectionError，也不在这里接
            if e.code in (PARKED, STALE_LEASE):
                raise
            return await super().count_tokens(messages, tools)


def _tool_choice_to_json(tool_choice: Any) -> str | None:
    """线上是 `str | null`（附录 E 的 model.call）。AgentScope 2.0.11 的 Agent 只会设
    ToolChoice(mode=…)，不设 tools，所以只传 mode；控制服务那边按 mode 还原。"""
    if tool_choice is None or isinstance(tool_choice, str):
        return tool_choice
    return tool_choice.mode


CURRENT_CALL_ID: ContextVar[str] = ContextVar("CURRENT_CALL_ID")


class CallIdMiddleware(MiddlewareBase):
    """把当前工具调用的 id 放进 CURRENT_CALL_ID，GatewayTool 转发时带上（这个钩子只包住工具的执行）。"""

    async def on_acting(self, agent, input_kwargs, next_handler):
        CURRENT_CALL_ID.set(input_kwargs["tool_call"].id)
        async for x in next_handler(**input_kwargs):
            yield x


class AllowAllPermissions(MiddlewareBase):
    """AgentScope 默认会在每次工具调用前问用户；MEgent 的分档由控制服务的工具网关强制，
    这里的权限引擎不是安全边界。由 runner 固定装上。"""

    async def on_check_permission(self, agent, input_kwargs, next_handler) -> PermissionDecision:
        return PermissionDecision(behavior=PermissionBehavior.ALLOW, message=_GATEWAY_ENFORCES)


class NoAutoCompaction(MiddlewareBase):
    """关掉 AgentScope 自带的上下文压缩（第十八轮审阅）：它会用同一个模型写摘要，
    控制服务把摘要当普通 MODEL_TEXT 记下，却不记 COMPACTION，重建时对不上。阶段 0 不做压缩。"""

    async def on_compress_context(self, agent, input_kwargs, next_handler) -> None:
        return None                             # 不调 next_handler


class GatewayTool(ToolBase):
    is_concurrency_safe = False
    is_read_only = False
    reply_key: str = ""

    def __init__(self, rpc, lease: dict, spec: ToolSpec) -> None:
        super().__init__()
        self.rpc = rpc
        self.lease = lease
        self.name = spec.name
        self.description = spec.description
        self.input_schema = spec.input_schema

    async def call(self, **kwargs: Any) -> ToolChunk:
        result = await self.rpc.call("tool.invoke", {
            "lease": self.lease, "reply_key": self.reply_key, "tool_name": self.name,
            "call_id": CURRENT_CALL_ID.get(), "args": kwargs})
        return tool_chunk_from_dict(result)

    async def check_permissions(self, tool_input: dict, context: PermissionContext) -> PermissionDecision:
        # 和 AllowAllPermissions 是两层，任何一层都足以让工具执行，两层都装上
        return PermissionDecision(behavior=PermissionBehavior.ALLOW, message=_GATEWAY_ENFORCES)


def append_step(agent, inputs: list[dict], notes: list[str]) -> None:
    """控制服务给的插话和说明追加进上下文：插话是用户消息（和重建时一样带附件块），说明是提示块。"""
    for i in inputs:
        blocks = [TextBlock(text=i.get("text") or "")]
        if i.get("files"):
            blocks.append(attachments_block(i["files"]))
        agent.state.context.append(Msg(name="user", role="user", content=blocks))
    for n in notes:
        agent.state.context.append(Msg(name="system", role="assistant", content=[HintBlock(hint=n)]))


class StepMiddleware(MiddlewareBase):
    """每一轮推理之前问控制服务：有没有插话、说明；暂停等情况由它用 PARKED 叫停。"""

    def __init__(self, rpc, lease: dict) -> None:
        self.rpc = rpc
        self.lease = lease

    async def on_reasoning(self, agent, input_kwargs, next_handler):
        r = await self.rpc.call("task.before_reasoning", {"lease": self.lease})
        append_step(agent, r["inputs"], r["notes"])
        async for e in next_handler(**input_kwargs):
            yield e
