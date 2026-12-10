"""agent.sock 上给 agent 进程用的接口（第 7.1、7.4 节；附录 E）。

每次调用都带租约；任务编号必须和打招呼时认下的进程一致。模型位置、提示版本、工具组、
session_id 一律从数据库里这个任务的配置取，agent 传来的一概不认。
"""
from __future__ import annotations

from megent.db import transaction
from megent.harness.hints import CONFIG_CAUSES
from megent.i18n import t
from megent.harness.turns import Parked, TurnControl
from megent.control.supervisor import Supervisor, hello_handler
from megent.outbox import OutgoingKind
from megent.models.catalog import Slot
from megent.models.gateway import ModelFatal, ModelGateway, ModelUnavailable
from megent.rpc.protocol import PARKED, UNAUTHORIZED, RpcError
from megent.rpc.server import Handler, Principal
from megent.tasks.store import Lease, TaskConfig, TaskState, TaskStore
from megent.tools.gateway import ToolGateway
from megent.wire import chat_response_to_dict, lease_from_dict, msg_from_dict, tool_chunk_to_dict

MODEL_FAILED = -32010

AGENT_ALLOWED = {
    "agent_pending": frozenset({"agent.hello"}),
    "agent": frozenset({"model.call", "model.count_tokens", "tool.invoke", "task.before_reasoning",
                        "task.reply_ended"}),
}
# task.before_reasoning、task.reply_ended 不在里面：这两步都要做完
AGENT_CANCEL_ON_DISCONNECT = frozenset({"model.call", "model.count_tokens", "tool.invoke"})


class AgentApi:
    def __init__(self, tasks: TaskStore, model_gw: ModelGateway, tool_gw: ToolGateway, supervisor: Supervisor,
                 turns: TurnControl, pause=None):
        self._tasks = tasks
        self.model_gw = model_gw
        self.tool_gw = tool_gw
        self._supervisor = supervisor
        self._failures: dict[str, tuple[str, dict]] = {}
        self.turns = turns
        self.pause = pause                       # PauseService；None 时照阶段 0（记成没做完）

    def failure_reason(self, task_id: str) -> tuple[str, dict] | None:
        return self._failures.get(task_id)

    def _checked(self, principal: Principal, params: dict) -> tuple[Lease, TaskConfig]:
        lease = lease_from_dict(params["lease"])
        if principal.task_id != lease.task_id:
            raise RpcError(UNAUTHORIZED, "unauthorized")
        return lease, self._tasks.config(lease.task_id)

    async def _model_failed(self, task_id: str, e: ModelUnavailable | ModelFatal) -> RpcError:
        """重试 8 次都失败、或缺配置：系统暂停（第 7.6、7.9 节）；其余照阶段 0 记成没做完。"""
        if self.pause is not None:
            if isinstance(e, ModelUnavailable):
                detail = e.params.get("reason") or e.cause
                reason, key, params = "model_failing", "task.system_paused.model", {"reason": detail}
            elif e.cause in CONFIG_CAUSES:
                reason, key, params = "config_missing", "task.system_paused.config", {
                    "reason": t(e.text_key, **e.params)}
            else:
                reason = None
            if reason is not None:
                oid = None
                with transaction(self._tasks.conn):
                    if self.pause.pause_in_txn(task_id, by="system", reason=reason):
                        oid = self.pause.notifier.enqueue(
                            task_id, OutgoingKind.TEXT,
                            {"text_key": key, "params": {"title": self._tasks.get(task_id).title, **params}},
                            purpose="notice")
                if oid is not None:
                    await self.pause.notifier.announce(oid)
                if self._tasks.get(task_id).state is TaskState.PAUSED:
                    return RpcError(PARKED, reason)
        self._failures[task_id] = (e.text_key, e.params)
        return RpcError(MODEL_FAILED, e.text_key)

    async def _hello(self, principal: Principal, params: dict) -> dict:
        return await hello_handler(self._supervisor, principal, params)

    async def _model_call(self, principal: Principal, params: dict) -> dict:
        lease, cfg = self._checked(principal, params)
        try:
            r = await self.model_gw.call(lease, Slot(cfg.slot), cfg.session_id, params["reply_key"],
                                         cfg.prompt_version, [msg_from_dict(m) for m in params["messages"]],
                                         params.get("tools"), params.get("tool_choice"))
        except Parked as p:
            raise RpcError(PARKED, p.reason) from None
        except (ModelUnavailable, ModelFatal) as e:
            raise await self._model_failed(lease.task_id, e) from None
        return chat_response_to_dict(r)

    async def _count_tokens(self, principal: Principal, params: dict) -> int:
        lease, cfg = self._checked(principal, params)
        try:
            return await self.model_gw.count_tokens(lease, Slot(cfg.slot),
                                                    [msg_from_dict(m) for m in params["messages"]],
                                                    params.get("tools"))
        except Parked as p:
            raise RpcError(PARKED, p.reason) from None
        except (ModelUnavailable, ModelFatal) as e:
            raise await self._model_failed(lease.task_id, e) from None

    async def _tool_invoke(self, principal: Principal, params: dict) -> dict:
        lease, cfg = self._checked(principal, params)
        try:
            chunk = await self.tool_gw.invoke(lease, cfg, params["reply_key"], params["tool_name"],
                                              params["call_id"], params["args"])
        except Parked as p:
            raise RpcError(PARKED, p.reason) from None
        return tool_chunk_to_dict(chunk)

    async def _before_reasoning(self, principal: Principal, params: dict) -> dict:
        lease, _ = self._checked(principal, params)
        return await self.turns.before_reasoning(lease)

    async def _reply_ended(self, principal: Principal, params: dict) -> dict:
        lease, _ = self._checked(principal, params)
        return await self.turns.reply_ended(lease, params["final_text"])

    def handlers(self) -> dict[str, Handler]:
        return {"agent.hello": self._hello, "model.call": self._model_call,
                "model.count_tokens": self._count_tokens, "tool.invoke": self._tool_invoke,
                "task.before_reasoning": self._before_reasoning,
                "task.reply_ended": self._reply_ended}
