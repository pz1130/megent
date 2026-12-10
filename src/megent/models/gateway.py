"""模型网关（设计第 7.6、8.3 节）：所有模型调用都从控制服务这里出去。

- 发请求前脱敏（附录 G），思考块不动；
- 临时错误按 RETRY_DELAYS 重试，服务端给了等待时间就按它等（最多 5 分钟）；不自动换别家模型；
- 每次真正发请求前、拿到结果后都核对租约："停"了的任务不再发请求，晚到的结果丢掉；
- 结果逐块记进对话历史（不记思考块）；
- cancel_task 取消控制服务里还在跑的调用。AgentScope 2.0.11 会自己接住 CancelledError、
  回一个 INTERRUPTED 结果（agentscope/model/_base.py:221、:285），所以取消要靠
  asyncio.current_task().cancelling() 自己查，不能只等异常。
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
import traceback
from urllib.parse import urlparse
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

import anthropic
import httpx
import httpx2
import openai
from agentscope.message import (DataBlock, HintBlock, Msg, TextBlock, ToolCallBlock,
                                ToolResultBlock)
from agentscope.model import ChatResponse
from agentscope.model._model_response import FinishedReason

from megent.harness.budget import Budget
from megent.history.store import EntryKind, HistoryStore
from megent.keychain import KeychainLocked
from megent.logs import log_event
from megent.models.catalog import Slot, SlotChoice, build_model, load_providers, slot_choice
from megent.models.thinking import (ThinkingSpec, apply_thinking_to_params, caps_key, default_on_shape,
                                    is_param_rejection, record_thinking_rejection, resolve_thinking)
from megent.secrets.redact import Redactor
from megent.tasks.store import Lease, TaskStore

log = logging.getLogger("megent.models")

RETRY_DELAYS = (2, 4, 8, 16, 32, 60, 60, 60)   # 8 次重试，最坏约 4 分钟（第 7.6 节）
SERVER_WAIT_CAP_S = 300                         # 服务端要求等更久也只等 5 分钟
HEALTH_SAME_FAILURES = 3
# 流中途收到的 error 事件里，这几种是临时的（anthropic 的 overloaded_error 等）
_TRANSIENT_STREAM_ERROR_TYPES = frozenset({"overloaded_error", "api_error", "rate_limit_error"})

_NETWORK_ERRORS = (
    httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError, httpx.ReadError,
    # openai / anthropic / google-genai 实际用的是 httpx2（httpx 的分叉，类不互为子类）；
    # anthropic 的流中途断网会把 httpx2 的异常原样抛出来（anthropic/_streaming.py:119）
    httpx2.TimeoutException, httpx2.ConnectError, httpx2.RemoteProtocolError, httpx2.ReadError,
    openai.APIConnectionError, openai.APITimeoutError,
    anthropic.APIConnectionError, anthropic.APITimeoutError,
)


@dataclass(frozen=True)
class Retryable:
    after: float | None
    cause: str


@dataclass(frozen=True)
class Fatal:
    cause: str


@dataclass(frozen=True)
class ModelError:
    at: float
    cause: str
    detail: str = ""
    network: bool = False       # 连不上、超时、连接中途断了
    host: str = ""              # 出错的是哪家服务（地址），首页提示里写给用户看


# 没填地址的供应商用的是 SDK 默认地址
_DEFAULT_HOSTS = {"anthropic": "api.anthropic.com", "openai": "api.openai.com", "gemini": "generativelanguage.googleapis.com",
                  "deepseek": "api.deepseek.com", "dashscope": "dashscope.aliyuncs.com", "moonshot": "api.moonshot.cn",
                  "zhipu": "open.bigmodel.cn"}


def provider_host(cfg) -> str:
    """首页提示里说"哪家连不上"用的地址：填了 base_url 就是它的主机名，否则是这类供应商的默认地址。"""
    base_url = getattr(cfg, "base_url", None)
    if base_url:
        return urlparse(base_url).hostname or base_url
    kind = getattr(cfg, "kind", None)
    return _DEFAULT_HOSTS.get(str(kind.value if kind is not None and hasattr(kind, "value") else kind), getattr(cfg, "id", ""))


def model_health_problem(error: ModelError) -> dict:
    """同一种错连续出现时首页要说的话：按错误种类说人话、说清是哪家服务、该怎么办；原始报错只进日志。"""
    host = error.host or "?"
    status = int(error.cause[5:]) if error.cause.startswith("http_") and error.cause[5:].isdigit() else None
    if error.network:
        return {"text_key": "health.model_unreachable", "params": {"host": host}}
    if status in (401, 403):
        return {"text_key": "health.model_key_rejected", "params": {"host": host}}
    if status == 429:
        return {"text_key": "health.model_rate_limited", "params": {"host": host}}
    if (status is not None and 500 <= status <= 599) or error.cause == "stream_error":
        return {"text_key": "health.model_server_error", "params": {"host": host}}
    reason = (error.detail or error.cause).strip().splitlines()[0] if (error.detail or error.cause).strip() else error.cause
    if len(reason) > 120:
        reason = reason[:119] + "…"
    return {"text_key": "health.model_failing", "params": {"reason": reason}}


class _ModelProblem(Exception):
    """t(text_key, **params) 就是给用户看的原因；cause 只是错误种类，可以进日志。"""

    def __init__(self, cause: str, text_key: str, params: dict):
        super().__init__(cause)
        self.cause, self.text_key, self.params = cause, text_key, params


class ModelUnavailable(_ModelProblem):
    pass


class ModelFatal(_ModelProblem):
    pass


def _status_of(exc: BaseException) -> int | None:
    status = getattr(exc, "status_code", None)            # openai / anthropic 的 APIStatusError
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    code = getattr(exc, "code", None)                     # google-genai 的 APIError
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    return None


def _retry_after(exc: BaseException) -> float | None:
    headers = getattr(getattr(exc, "response", None), "headers", None)
    if headers is None:
        return None
    try:
        value = float(headers.get("retry-after"))
    except (TypeError, ValueError):                       # 没有，或者是 HTTP 日期格式
        return None
    return value if math.isfinite(value) and value > 0 else None


def _stream_error_type(exc: BaseException) -> str | None:
    t = getattr(exc, "type", None)
    if isinstance(t, str):
        return t
    body = getattr(exc, "body", None)
    err = body.get("error") if isinstance(body, dict) else None
    t = err.get("type") if isinstance(err, dict) else None
    return t if isinstance(t, str) else None


def classify(exc: BaseException) -> Retryable | Fatal:
    """cause 只写错误种类，用于健康统计、记账与分类；具体错误信息另由 format_error_detail 脱敏后展示给用户。"""
    status = _status_of(exc)
    if status is not None and status < 400:
        # 流已经开始（HTTP 200）之后服务端发来 error 事件：SDK 用原来那个 200 的响应造 APIStatusError
        # （anthropic/_streaming.py:98-111），状态码说明不了问题，看错误类型
        return (Retryable(_retry_after(exc), "stream_error")
                if _stream_error_type(exc) in _TRANSIENT_STREAM_ERROR_TYPES else Fatal("stream_error"))
    if status is not None:
        cause = f"http_{status}"
        if status in (408, 429) or 500 <= status <= 599:
            return Retryable(_retry_after(exc), cause)
        return Fatal(cause)
    if isinstance(exc, _NETWORK_ERRORS):
        return Retryable(None, type(exc).__name__)
    if isinstance(exc, openai.APIError):
        # 没有状态码的 APIError：openai 的流中途收到 error 事件时抛的（openai/_streaming.py）
        return Retryable(None, type(exc).__name__)
    return Fatal(type(exc).__name__)


def _extract_body_message(body) -> str:
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            msg = err.get("message") or err.get("msg")
            err_type = err.get("type") or err.get("code")
            if isinstance(msg, str) and msg.strip():
                if err_type is not None and str(err_type).strip() and str(err_type) not in msg:
                    return f"{err_type}: {msg.strip()}"
                return msg.strip()
        elif isinstance(err, str) and err.strip():
            return err.strip()
        # MiniMax 等厂商常用的 base_resp 格式
        base_resp = body.get("base_resp")
        if isinstance(base_resp, dict):
            code = base_resp.get("status_code")
            smsg = base_resp.get("status_msg")
            if isinstance(smsg, str) and smsg.strip():
                return f"{code}: {smsg.strip()}" if code is not None else smsg.strip()
        for key in ("message", "msg", "detail"):
            val = body.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        if body:
            try:
                return json.dumps(body, ensure_ascii=False)
            except Exception:
                return str(body)
    elif isinstance(body, str) and body.strip():
        return body.strip()
    return ""


def _extract_response_text(exc: BaseException) -> str:
    resp = getattr(exc, "response", None)
    if resp is None:
        return ""
    try:
        text = resp.text
    except Exception:
        return ""
    if not isinstance(text, str) or not text.strip():
        return ""
    raw = text.strip()
    if raw.startswith("{") and raw.endswith("}"):
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            extracted = _extract_body_message(parsed)
            if extracted:
                return extracted
    return raw


def _extract_error_message(exc: BaseException) -> str:
    """从 SDK / HTTP 响应体 / Python 异常中提取模型或服务端返回的具体报错信息。"""
    body_msg = _extract_body_message(getattr(exc, "body", None))
    if body_msg:
        return body_msg
    resp_msg = _extract_response_text(exc)
    if resp_msg:
        return resp_msg
    msg = getattr(exc, "message", None)
    if isinstance(msg, str) and msg.strip():
        return msg.strip()
    return str(exc).strip()


def _innermost_location(exc: BaseException) -> str | None:
    tb = exc.__traceback__
    if tb is None:
        return None
    frames = traceback.extract_tb(tb)
    if not frames:
        return None
    last = frames[-1]
    name = os.path.basename(last.filename) if last.filename else ""
    if not name:
        return None
    return f"{name}:{last.lineno} in {last.name}"


def format_error_detail(exc: BaseException | None, *, cause: str | None = None,
                        redactor: Redactor | None = None, max_len: int = 800) -> str:
    """生成给用户看和进日志的具体报错信息（含模型返回的错误体，始终经过脱敏并截断）。"""
    if exc is None:
        return cause or ""
    prefix = cause or type(exc).__name__
    msg = _extract_error_message(exc)
    # 压缩多余空白/换行，避免聊天里刷屏
    msg = " ".join(msg.split()) if msg else ""
    is_http_or_net = _status_of(exc) is not None or isinstance(exc, (*_NETWORK_ERRORS, openai.APIError))
    loc = None if is_http_or_net else _innermost_location(exc)
    if msg and msg != prefix and not msg.startswith(f"{prefix}:"):
        detail = f"{prefix}: {msg}"
    elif msg:
        detail = msg
    else:
        detail = prefix
    if exc.__cause__ is not None:
        cause_msg = " ".join(_extract_error_message(exc.__cause__).split())
        cause_type = type(exc.__cause__).__name__
        cause_text = f"{cause_type}: {cause_msg}" if cause_msg else cause_type
        if cause_text not in detail:
            detail = f"{detail} | cause: {cause_text}"
    if loc and loc not in detail:
        detail = f"{detail} ({loc})"
    redacted = (redactor or Redactor()).redact(detail).text
    if len(redacted) > max_len:
        redacted = redacted[: max_len - 1].rstrip() + "…"
    return redacted


def _redact_block(r: Redactor, b):
    if isinstance(b, TextBlock):
        return b.model_copy(update={"text": r.redact(b.text).text})
    if isinstance(b, HintBlock):
        hint = (r.redact(b.hint).text if isinstance(b.hint, str)
                else [_redact_block(r, x) for x in b.hint])
        return b.model_copy(update={"hint": hint})
    if isinstance(b, ToolCallBlock):
        return b.model_copy(update={"input": r.redact_json(b.input).text})   # 仍是合法 JSON
    if isinstance(b, ToolResultBlock):
        out = (r.redact(b.output).text if isinstance(b.output, str)
               else [_redact_block(r, x) for x in b.output])
        return b.model_copy(update={"output": out})
    return b   # ThinkingBlock 原样不动：有的供应商校验思考块签名；DataBlock 不是文字


def redact_messages(redactor: Redactor, messages: list[Msg]) -> list[Msg]:
    """返回脱敏后的副本，不改传进来的对象。"""
    return [m.model_copy(update={"content": [_redact_block(redactor, b) for b in m.content]})
            for m in messages]


def estimate_tokens(messages: list[Msg], tools: list[dict] | None) -> int:
    """模型的计数接口不通时的粗估：字节数除以 3（中文一个字约 3 字节、算一个 token；英文会估多，宁多勿少）。"""
    payload = [m.model_dump(mode="json") for m in messages] + (tools or [])
    return math.ceil(len(json.dumps(payload, ensure_ascii=False).encode()) / 3)


async def count_input(model, messages: list[Msg], tools: list[dict] | None, provider: str) -> int:
    try:
        count = await model.count_tokens(messages, tools)
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            _check_cancel()
            return count
    except Exception as exc:
        log_event(log, "model.count_tokens_failed", provider=provider, error_type=type(exc).__name__)
    _check_cancel()
    return estimate_tokens(messages, tools)


def response_usage(response: ChatResponse, counted_input: int) -> tuple[int, int]:
    usage = response.usage
    if usage is not None:
        return usage.input_tokens or 0, usage.output_tokens or 0
    written = sum(len(block.text.encode()) for block in response.content if isinstance(block, TextBlock))
    return counted_input, math.ceil(written / 3)


def _check_cancel() -> None:
    """SDK 吞掉了取消时，取消请求还挂在任务上；查到了就按取消处理，什么都不记、不重试。"""
    task = asyncio.current_task()
    if task is not None and task.cancelling() > 0:
        raise asyncio.CancelledError()


class _StreamBroken(Exception):
    """流跑完都没有 is_last=True 的结果。"""


async def run_attempt(model, messages, tools, tool_choice, received: list[str],
                      streaming: list[bool]) -> ChatResponse:
    """一次模型调用尝试：非流式直接返回，流式逐块读，把文字块收进 received，流中返回 is_last 的那一块。
    由 ModelGateway 和 BackgroundModel 共用（第 7.6 节的重试规则在各自的 _call 里）。"""
    res = await model(messages=messages, tools=tools, tool_choice=tool_choice)
    _check_cancel()
    if isinstance(res, ChatResponse):
        return res
    streaming[0] = True
    final: ChatResponse | None = None
    try:
        async for chunk in res:
            _check_cancel()
            if chunk.is_last:
                final = chunk
            else:
                received.extend(b.text for b in chunk.content if isinstance(b, TextBlock))
    finally:
        aclose = getattr(res, "aclose", None)
        if aclose is not None:
            await aclose()
    _check_cancel()
    if final is None:
        raise _StreamBroken()
    return final


class ModelGateway:
    def __init__(self, tasks: TaskStore, history: HistoryStore, settings, keychain,
                 model_factory: Callable = build_model, sleep: Callable = asyncio.sleep,
                 clock: Callable[[], float] = time.time, gate=None, *, budget: Budget | None = None,
                 push=None):
        self._tasks, self._history, self._settings, self._keychain = tasks, history, settings, keychain
        self._factory, self._sleep, self._clock = model_factory, sleep, clock
        self._gate = gate                               # StepGate：暂停、等回答的任务不再发新请求
        self._budget = budget
        self._push = push
        self._errors: deque[ModelError] = deque(maxlen=20)
        self._inflight: dict[str, set[asyncio.Task]] = {}

    # ---- 取消 ----

    def _register(self, task_id: str) -> asyncio.Task | None:
        me = asyncio.current_task()
        if me is not None:
            self._inflight.setdefault(task_id, set()).add(me)
        return me

    def _unregister(self, task_id: str, me: asyncio.Task | None) -> None:
        group = self._inflight.get(task_id)
        if group is not None and me is not None:
            group.discard(me)
            if not group:
                del self._inflight[task_id]

    def cancel_task(self, task_id: str) -> int:
        n = 0
        for t in list(self._inflight.get(task_id, ())):
            if not t.done() and t.cancelling() == 0:
                t.cancel()
                n += 1
        return n

    # ---- 健康 ----

    def _note_failure(self, task_id: str, cause: str, attempt: int, detail: str | None = None, *,
                      network: bool = False, host: str = "") -> None:
        self._errors.append(ModelError(self._clock(), cause, detail or cause, network, host))
        extra = {"detail": detail} if detail and detail != cause else {}
        log_event(log, "model.call_failed", task_id=task_id, cause=cause, attempt=attempt, **extra)

    def health_problem(self) -> dict | None:
        recent = list(self._errors)[-HEALTH_SAME_FAILURES:]
        if len(recent) == HEALTH_SAME_FAILURES and len({e.cause for e in recent}) == 1:
            return model_health_problem(recent[-1])
        return None

    # ---- 位置、供应商、key ----

    async def _resolve(self, lease: Lease | None, slot: Slot):
        if lease is not None:
            self._tasks.validate(lease)
        choice = slot_choice(self._settings, slot)
        if lease is not None and slot is Slot.WORK:
            # 发送框给这个任务选了模型、而且那个服务商还在：用它；否则用设置里的干活模型
            t = self._tasks.config(lease.task_id)
            if t.chosen_provider and t.chosen_model and t.chosen_provider in load_providers(self._settings):
                choice = SlotChoice(t.chosen_provider, t.chosen_model)
        if choice is None:
            raise ModelFatal(cause="slot_unset", text_key="health.models_unset", params={})
        cfg = load_providers(self._settings).get(choice.provider_id)
        if cfg is None or not choice.model:
            raise ModelFatal(cause="provider_missing", text_key="health.provider_missing",
                             params={"id": choice.provider_id})
        name = f"model:{choice.provider_id}"
        try:
            key = await self._keychain.get(name)
        except KeychainLocked:
            raise ModelFatal(cause="keychain_locked", text_key="health.keychain_locked", params={}) from None
        if key is None:
            raise ModelFatal(cause="key_missing", text_key="health.key_missing", params={"name": name})
        return cfg, choice.model, key

    # ---- 探测 ----

    async def probe(self, slot: Slot) -> bool:
        """不属于任何任务：发一条最短的请求，看模型通没通。任何错误都返回 False；走预算预留（scope=probe）。"""
        if self._settings.get("system.paused_all") or self._settings.get("system.quarantine"):
            return False
        hold = None
        try:
            cfg, model_name, key = await self._resolve(None, slot)
            if self._settings.get("system.paused_all") or self._settings.get("system.quarantine"):
                return False
            model = self._factory(cfg, model_name, key, max_output_tokens=1)
            messages = [Msg(name="system", role="system", content=[TextBlock(text="ping")]),
                        Msg(name="user", role="user", content=[TextBlock(text="ping")])]
            counted = await count_input(model, messages, None, cfg.id)
            if self._settings.get("system.paused_all") or self._settings.get("system.quarantine"):
                return False
            if self._budget is not None:
                hold = self._budget.reserve("probe", cfg.id, counted, 1)
                self._budget.mark_dispatched(hold)
            cause, final = None, None
            try:
                final = await run_attempt(model, messages, None, None, [], [False])
            except asyncio.CancelledError:
                if hold is not None:
                    self._budget.cancel(hold)
                    hold = None
                raise
            except Exception as exc:
                cause = classify(exc).cause
            if hold is not None:
                in_tok, out_tok = response_usage(final, counted) if final is not None else (0, 0)
                self._budget.record_attempt(hold, job="probe", template_version="probe", slot=slot.value,
                                            provider=cfg.id, model=model_name, input_tokens=in_tok,
                                            output_tokens=out_tok, cause=cause)
                hold = None
            return cause is None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if hold is not None:
                self._budget.release(hold)
            log_event(log, "model.probe_failed", error_type=type(exc).__name__)
            return False

    # ---- 计数 ----

    async def count_tokens(self, lease: Lease, slot: Slot, messages: list[Msg],
                           tools: list[dict] | None) -> int:
        me = self._register(lease.task_id)
        try:
            await self._can_start(lease)
            cfg, model_name, key = await self._resolve(lease, slot)
            await self._can_start(lease)                # 读钥匙串期间可能暂停或停止
            messages = redact_messages(self._history.redactor, messages)
            model = self._factory(cfg, model_name, key, max_output_tokens=cfg.max_output_tokens)
            return await count_input(model, messages, tools, cfg.id)
        finally:
            self._unregister(lease.task_id, me)

    # ---- 调用 ----

    async def call(self, lease: Lease, slot: Slot, session_id: str, reply_key: str, prompt_version: str,
                   messages: list[Msg], tools: list[dict] | None, tool_choice: str | None) -> ChatResponse:
        me = self._register(lease.task_id)
        try:
            return await self._call(lease, slot, session_id, reply_key, prompt_version,
                                    messages, tools, tool_choice)
        finally:
            self._unregister(lease.task_id, me)

    async def _attempt(self, model, messages, tools, tool_choice, received: list[str],
                       streaming: list[bool]) -> ChatResponse:
        return await run_attempt(model, messages, tools, tool_choice, received, streaming)

    async def _can_start(self, lease: Lease) -> None:
        if self._gate is not None:
            await self._gate.check(lease)
        else:
            self._tasks.validate(lease)

    async def _reserve(self, lease, task_id, cfg, input_tokens, max_output_tokens=None):
        out_tokens = cfg.max_output_tokens if max_output_tokens is None else max_output_tokens
        return self._budget.reserve(f"task:{task_id}", cfg.id, input_tokens, out_tokens)

    async def _call(self, lease, slot, session_id, reply_key, prompt_version, messages, tools, tool_choice):
        await self._can_start(lease)
        cfg, model_name, key = await self._resolve(lease, slot)
        messages = redact_messages(self._history.redactor, messages)   # 附录 G：发给模型的请求里不能有 key
        task_id = lease.task_id
        spec: ThinkingSpec | None = None
        model_caps: dict | None = None
        reserve_max_tokens = cfg.max_output_tokens
        if slot is Slot.WORK:
            task_cfg = self._tasks.config(task_id)
            all_caps = self._settings.get("models.thinking_caps") or {}
            model_caps = all_caps.get(caps_key(cfg, model_name))
            spec = resolve_thinking(cfg.kind, task_cfg.thinking, task_cfg.effort, model_caps)
            _, _, expanded = apply_thinking_to_params(cfg.kind, spec, cfg.max_output_tokens)
            reserve_max_tokens = expanded if expanded is not None else cfg.max_output_tokens
            model = self._factory(cfg, model_name, key, max_output_tokens=cfg.max_output_tokens,
                                  thinking=task_cfg.thinking, effort=task_cfg.effort,
                                  caps=model_caps, thinking_spec=spec)
        else:
            model = self._factory(cfg, model_name, key, max_output_tokens=cfg.max_output_tokens)
        meta = {"slot": slot.value, "provider": cfg.id, "model": model_name, "prompt_version": prompt_version}
        attempt = 0
        thinking_fallback_used = False
        while True:
            _check_cancel()
            await self._can_start(lease)
            received: list[str] = []
            streaming = [False]
            failure: Retryable | Fatal | None = None
            raw_exc: Exception | None = None
            final: ChatResponse | None = None
            hold = None
            counted_input = 0
            if self._budget is not None:
                counted_input = await count_input(model, messages, tools, cfg.id)
                await self._can_start(lease)                   # 计数期间可能暂停了
                hold = await self._reserve(lease, task_id, cfg, counted_input, reserve_max_tokens)
            try:
                if attempt == 0 and slot is Slot.WORK:
                    self._tasks.set_work_model(task_id, f"{cfg.id}/{model_name}")
                if hold is not None:
                    self._budget.mark_dispatched(hold)
                try:
                    final = await self._attempt(model, messages, tools, tool_choice, received, streaming)
                except _StreamBroken:
                    failure = Retryable(None, "stream_interrupted")
                except Exception as exc:
                    _check_cancel()
                    raw_exc = exc
                    failure = classify(exc)
                    if isinstance(failure, Retryable) and streaming[0]:
                        failure = Retryable(failure.after, "stream_interrupted")
                _check_cancel()
                if final is not None and final.finished_reason == FinishedReason.INTERRUPTED:
                    received = [b.text for b in final.content if isinstance(b, TextBlock)] or received
                    failure, final = Retryable(None, "stream_interrupted"), None
            except asyncio.CancelledError:
                if hold is not None:
                    self._budget.cancel(hold)
                raise

            if hold is not None:
                in_tok, out_tok = response_usage(final, counted_input) if final is not None else (0, 0)
                self._budget.record_attempt(hold, job=f"task:{task_id}", template_version=prompt_version,
                                            slot=slot.value, provider=cfg.id, model=model_name,
                                            input_tokens=in_tok, output_tokens=out_tok,
                                            cause=failure.cause if failure is not None else None)

            if failure is None:
                _check_cancel()
                self._tasks.validate(lease)             # 晚到的结果：已经"停"了就丢掉，什么都不记
                self._errors.clear()
                self._record(session_id, reply_key, meta, final, task_id)
                return final

            # 保险：真跑时因为思考/强度参数被拒，去掉强度、改用"开"的形状原地重试一次（不算进 RETRY_DELAYS）
            if (slot is Slot.WORK and spec is not None and (spec.sent_off or spec.sent_effort)
                    and not thinking_fallback_used and not received
                    and raw_exc is not None and is_param_rejection(raw_exc)):
                thinking_fallback_used = True
                which = "off" if spec.sent_off and not spec.sent_effort else (
                    "effort" if spec.sent_effort and not spec.sent_off else "both"
                )
                model_caps = record_thinking_rejection(
                    self._settings, caps_key(cfg, model_name),
                    rejected_off=spec.sent_off, rejected_effort=spec.sent_effort,
                    default_on_shape=default_on_shape(cfg.kind),
                )
                log_event(log, "model.thinking_param_rejected",
                          provider=cfg.id, model=model_name, param=which)
                if self._push is not None:
                    try:
                        await self._push("settings.changed", {})
                    except Exception as push_exc:
                        log_event(log, "model.thinking_push_failed", error_type=type(push_exc).__name__)
                fallback_shape = model_caps.get("on_shape") or "none"
                spec = ThinkingSpec(mode="on", shape=fallback_shape, effort=None,
                                    sent_off=False, sent_effort=False)
                _, _, expanded = apply_thinking_to_params(cfg.kind, spec, cfg.max_output_tokens)
                reserve_max_tokens = expanded if expanded is not None else cfg.max_output_tokens
                model = self._factory(cfg, model_name, key, max_output_tokens=cfg.max_output_tokens,
                                      thinking="on", effort=None, caps=model_caps, thinking_spec=spec)
                continue

            if isinstance(failure, Retryable) and failure.cause == "stream_interrupted":
                _check_cancel()
                self._tasks.validate(lease)
                self._history.append(session_id, EntryKind.INTERRUPTED,
                                     {"partial_text": "".join(received), **meta},
                                     role="assistant", as_msg_id=reply_key)
            reason_detail = format_error_detail(raw_exc, cause=failure.cause, redactor=self._history.redactor)
            self._note_failure(task_id, failure.cause, attempt, detail=reason_detail,
                               network=failure.cause == "stream_interrupted"
                               or (raw_exc is not None and isinstance(raw_exc, _NETWORK_ERRORS)),
                               host=provider_host(cfg))
            if isinstance(failure, Fatal):
                raise ModelFatal(cause=failure.cause, text_key="health.model_failing",
                                 params={"reason": reason_detail})
            if attempt >= len(RETRY_DELAYS):
                raise ModelUnavailable(cause=failure.cause, text_key="health.model_failing",
                                       params={"reason": reason_detail})
            delay = min(failure.after, SERVER_WAIT_CAP_S) if failure.after else RETRY_DELAYS[attempt]
            _check_cancel()
            await self._sleep(delay)
            _check_cancel()
            attempt += 1

    def _record(self, session_id: str, reply_key: str, meta: dict, res: ChatResponse, task_id: str) -> None:
        for i, b in enumerate(res.content):
            if isinstance(b, TextBlock):
                self._history.append(session_id, EntryKind.MODEL_TEXT, {"text": b.text, **meta},
                                     role="assistant", as_msg_id=reply_key, as_block_id=str(i))
            elif isinstance(b, ToolCallBlock):
                # 笔记正文只由 NoteStore 持久化。保留调用标识，让历史仍能配对工具结果。
                recorded_input = "{}" if b.name == "Note" else b.input
                self._history.append(session_id, EntryKind.MODEL_TOOL_CALL,
                                     {"name": b.name, "input": recorded_input, **meta},
                                     role="assistant", as_msg_id=reply_key, as_block_id=b.id)
            elif isinstance(b, DataBlock):
                log_event(log, "model.data_block_skipped", task_id=task_id)
            # ThinkingBlock 不进历史（第 8.3 节）
