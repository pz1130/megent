"""思考开关与强度控制：参数映射、能力检测与拒绝回退。"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from agentscope.message import Msg, TextBlock

from megent.aio import spawn
from megent.db import now_iso, transaction
from megent.keychain import KeychainLocked
from megent.logs import log_event
from megent.models.catalog import (ProviderConfig, ProviderKind, Slot, SlotChoice, build_model, load_providers,
                                   slot_choice)

log = logging.getLogger("megent.models.thinking")

PROBE_MAX_TOKENS = 128
PROBE_TRANSIENT_COOLDOWN_S = 30.0
ANTHROPIC_PROBE_BUDGET = 1024

_DEEPSEEK_EFFORT = {"low": "high", "medium": "high", "high": "max"}
_MOONSHOT_EFFORT = {"low": "low", "medium": "high", "high": "max"}
_BUDGET_EFFORT = {"low": 1024, "medium": 4096, "high": 16384}


@dataclass(frozen=True)
class ThinkingSpec:
    mode: str                 # "on" | "off"
    shape: str                # "adaptive" | "enabled" | "extra_body_enabled" | "none" | "disabled" | "minimal" | "extra_body_disabled"
    effort: str | None        # "low" | "medium" | "high" | None
    sent_off: bool = False
    sent_effort: bool = False


def caps_key(cfg: ProviderConfig, model_name: str) -> str:
    return f"{cfg.id}|{cfg.base_url or ''}|{model_name}"


def next_task_choice(settings) -> SlotChoice | None:
    """下一个新任务要用的模型：发送框选了（且服务商还在）就是它，否则是设置里的干活模型。"""
    pick = settings.get("tasks.model")
    if pick and pick.get("provider") in load_providers(settings):
        return SlotChoice(pick["provider"], pick["model"])
    return slot_choice(settings, Slot.WORK)


def work_caps_key(settings) -> str | None:
    choice = next_task_choice(settings)
    if choice is None or not choice.model:
        return None
    cfg = load_providers(settings).get(choice.provider_id)
    if cfg is None:
        return None
    return caps_key(cfg, choice.model)


def work_thinking_caps(settings) -> dict[str, Any] | None:
    """客户端设置的 models.work_thinking_caps：未设干活模型返回 None；未测出返回 {'checking': True}。"""
    key = work_caps_key(settings)
    if key is None:
        return None
    all_caps = settings.get("models.thinking_caps") or {}
    entry = all_caps.get(key)
    if entry is not None and not entry.get("provisional"):
        return dict(entry)
    return {"checking": True}


def _probed(settings, key: str) -> dict[str, Any] | None:
    """检测过的记录；真跑时被拒留下的临时记录不算（后台照样去检测）。"""
    entry = (settings.get("models.thinking_caps") or {}).get(key)
    return entry if entry is not None and not entry.get("provisional") else None


def on_candidates(kind: ProviderKind) -> tuple[str, ...]:
    match kind:
        case ProviderKind.ANTHROPIC | ProviderKind.ANTHROPIC_COMPAT:
            return ("adaptive", "enabled")
        case ProviderKind.ZHIPU:
            return ("extra_body_enabled",)
        case _:
            return ("enabled",)


def off_candidates(kind: ProviderKind) -> tuple[str, ...]:
    match kind:
        case ProviderKind.ANTHROPIC | ProviderKind.ANTHROPIC_COMPAT:
            return ("disabled",)
        case ProviderKind.OPENAI | ProviderKind.OPENAI_COMPAT:
            return ("none", "minimal")
        case ProviderKind.ZHIPU:
            return ("extra_body_disabled",)
        case _:
            return ("disabled",)


def default_on_shape(kind: ProviderKind) -> str:
    return on_candidates(kind)[0]


def default_off_shape(kind: ProviderKind) -> str:
    return off_candidates(kind)[0]


def resolve_thinking(kind: ProviderKind, thinking: str, effort: str,
                     caps: dict[str, Any] | None) -> ThinkingSpec:
    """根据任务配置和模型能力算出本次调用实际要发的思考/强度形状。"""
    if caps is not None:
        if thinking == "off" and caps.get("off"):
            return ThinkingSpec(
                mode="off",
                shape=caps.get("off_shape") or default_off_shape(kind),
                effort=None,
                sent_off=True,
                sent_effort=False,
            )
        on_shape = caps.get("on_shape") or "none"
        use_effort = effort if (caps.get("effort") and kind is not ProviderKind.ZHIPU) else None
        return ThinkingSpec(
            mode="on",
            shape=on_shape,
            effort=use_effort,
            sent_off=False,
            sent_effort=use_effort is not None,
        )
    if thinking == "off":
        return ThinkingSpec(
            mode="off",
            shape=default_off_shape(kind),
            effort=None,
            sent_off=True,
            sent_effort=False,
        )
    use_effort = effort if kind is not ProviderKind.ZHIPU else None
    return ThinkingSpec(
        mode="on",
        shape=default_on_shape(kind),
        effort=use_effort,
        sent_off=False,
        sent_effort=use_effort is not None,
    )


def apply_thinking_to_params(
    kind: ProviderKind,
    spec: ThinkingSpec,
    max_output_tokens: int | None,
) -> tuple[dict[str, Any], dict[str, Any] | None, int | None]:
    """把 ThinkingSpec 翻译成 AgentScope Parameters 参数、extra_body 以及扩大后的 max_tokens。"""
    params: dict[str, Any] = {}
    extra_body: dict[str, Any] | None = None
    effective_max = max_output_tokens

    match kind:
        case ProviderKind.ANTHROPIC | ProviderKind.ANTHROPIC_COMPAT:
            if spec.mode == "off":
                params["thinking_mode"] = "disabled"
            else:
                if spec.shape == "adaptive":
                    params["thinking_mode"] = "adaptive"
                elif spec.shape == "enabled":
                    params["thinking_mode"] = "enabled"
                    base_max = max_output_tokens or 8192
                    budget = ANTHROPIC_PROBE_BUDGET if base_max <= 2048 else min(4096, base_max // 2)
                    params["thinking_budget"] = budget
                    # Anthropic 要求 max_tokens > budget_tokens；与 AgentScope 的自动扩大保持一致，方便预算预留
                    if budget >= base_max:
                        effective_max = budget + 1024
                if spec.effort is not None:
                    params["reasoning_effort"] = spec.effort
        case ProviderKind.OPENAI | ProviderKind.OPENAI_COMPAT:
            if spec.mode == "off":
                # OpenAIChatModel 只在 thinking_enable 为真时发送 reasoning_effort
                params["thinking_enable"] = True
                params["reasoning_effort"] = spec.shape if spec.shape in ("none", "minimal") else "none"
            else:
                if spec.shape == "enabled":
                    params["thinking_enable"] = True
                if spec.effort is not None:
                    params["thinking_enable"] = True
                    params["reasoning_effort"] = spec.effort
        case ProviderKind.ZHIPU:
            if spec.mode == "off":
                extra_body = {"thinking": {"type": "disabled"}}
            elif spec.shape == "extra_body_enabled":
                extra_body = {"thinking": {"type": "enabled"}}
        case ProviderKind.DEEPSEEK:
            if spec.mode == "off":
                params["thinking_enable"] = False
            else:
                if spec.shape == "enabled":
                    params["thinking_enable"] = True
                if spec.effort is not None:
                    params["reasoning_effort"] = _DEEPSEEK_EFFORT[spec.effort]
        case ProviderKind.DASHSCOPE:
            if spec.mode == "off":
                params["thinking_enable"] = False
            else:
                if spec.shape == "enabled":
                    params["thinking_enable"] = True
                if spec.effort is not None:
                    params["thinking_budget"] = _BUDGET_EFFORT[spec.effort]
        case ProviderKind.GEMINI:
            if spec.mode == "off":
                params["thinking_enable"] = False
            else:
                if spec.shape == "enabled":
                    params["thinking_enable"] = True
                if spec.effort is not None:
                    params["thinking_budget"] = _BUDGET_EFFORT[spec.effort]
        case ProviderKind.MOONSHOT:
            if spec.mode == "off":
                params["thinking_enable"] = False
            else:
                if spec.shape == "enabled":
                    params["thinking_enable"] = True
                if spec.effort is not None:
                    params["reasoning_effort"] = _MOONSHOT_EFFORT[spec.effort]

    return params, extra_body, effective_max


def is_param_rejection(exc: BaseException) -> bool:
    """只认服务端明确拒绝请求参数（HTTP 400/422；HTTP 200 流中途发来的错误不算参数被拒）。"""
    status = getattr(exc, "status_code", None)
    if not (isinstance(status, int) and not isinstance(status, bool)):
        code = getattr(exc, "code", None)
        status = code if isinstance(code, int) and not isinstance(code, bool) else None
    if status is not None:
        return status in (400, 422)
    err_type = getattr(exc, "type", None)
    if not isinstance(err_type, str):
        body = getattr(exc, "body", None)
        err = body.get("error") if isinstance(body, dict) else None
        err_type = err.get("type") if isinstance(err, dict) else None
    return isinstance(err_type, str) and err_type in ("invalid_request_error", "invalid_request")


def record_thinking_rejection(
    settings,
    key: str,
    *,
    rejected_off: bool,
    rejected_effort: bool,
    default_on_shape: str = "none",
) -> dict[str, Any]:
    """真跑时被拒后更新该模型的能力记录（只改被拒的那一项；分不清就都改）。
    还没检测过时，其余几项是猜的：记成临时记录（provisional），后台检测照样跑、跑完覆盖；
    "开"的形状用这类模型默认的那个，不用 "none"（真 Claude 什么都不传就不想）。"""
    with transaction(settings._conn):
        all_caps = dict(settings.get("models.thinking_caps") or {})
        existing = dict(all_caps.get(key) or {})
        provisional = not existing or bool(existing.get("provisional"))
        off = existing.get("off", True)
        effort = existing.get("effort", True)
        on_shape = existing.get("on_shape", default_on_shape)
        off_shape = existing.get("off_shape")
        if rejected_off:
            off = False
            off_shape = None
        if rejected_effort:
            effort = False
        if not rejected_off and not rejected_effort:
            off = False
            off_shape = None
            effort = False
        entry: dict[str, Any] = {
            "off": bool(off),
            "effort": bool(effort),
            "on_shape": str(on_shape),
            "off_shape": off_shape,
            "checked_at": now_iso(),
        }
        if provisional:
            entry["provisional"] = True
        all_caps[key] = entry
        settings.set("models.thinking_caps", all_caps)
        return entry


async def _noop_push(method: str, params: dict) -> None:
    pass


class ThinkingProber:
    """后台探测干活模型对思考开关和思考强度的支持，每个 key 同时只跑一次。"""

    def __init__(
        self,
        settings,
        keychain,
        *,
        model_factory: Callable = build_model,
        budget=None,
        push: Callable[[str, dict], Awaitable[None]] = _noop_push,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._keychain = keychain
        self._factory = model_factory
        self._budget = budget
        self._push = push
        self._clock = clock
        self._in_flight: set[str] = set()
        self._cooldown_until: dict[str, float] = {}

    def is_checking(self, key: str) -> bool:
        return key in self._in_flight

    def schedule(self) -> bool:
        """若当前干活模型缺能力记录且未在探测、未在短暂冷却中，就在后台起一次探测。"""
        if self._settings.get("system.paused_all") or self._settings.get("system.quarantine"):
            return False
        key = work_caps_key(self._settings)
        if key is None:
            return False
        if _probed(self._settings, key) is not None:
            return False
        if key in self._in_flight:
            return False
        if self._clock() < self._cooldown_until.get(key, float("-inf")):
            return False
        self._in_flight.add(key)
        spawn(self._run_key(key), what="thinking_probe")
        return True

    async def _run_key(self, expected_key: str) -> None:
        try:
            await self.probe_work(_expected_key=expected_key, _already_claimed=True)
        finally:
            self._in_flight.discard(expected_key)

    async def probe_work(self, *, _expected_key: str | None = None,
                         _already_claimed: bool = False) -> dict[str, Any] | None:
        """探测当前干活模型的能力。网络/限流/超时等临时问题不写记录；成功则写入并推 settings.changed。"""
        if self._settings.get("system.paused_all") or self._settings.get("system.quarantine"):
            return None
        choice = next_task_choice(self._settings)
        if choice is None or not choice.model:
            return None
        cfg = load_providers(self._settings).get(choice.provider_id)
        if cfg is None:
            return None
        key = caps_key(cfg, choice.model)
        if _expected_key is not None and key != _expected_key:
            return None
        if (done := _probed(self._settings, key)) is not None:
            return done
        if not _already_claimed:
            if key in self._in_flight:
                return None
            self._in_flight.add(key)
        try:
            try:
                api_key = await self._keychain.get(f"model:{choice.provider_id}")
            except KeychainLocked:
                return None
            if not api_key:
                return None

            # 1. 开的形状
            on_shape = "none"
            for cand in on_candidates(cfg.kind):
                spec = ThinkingSpec(mode="on", shape=cand, effort=None)
                status = await self._probe_once(cfg, choice.model, api_key, spec)
                if status == "ok":
                    on_shape = cand
                    break
                if status == "transient":
                    self._cooldown_until[key] = self._clock() + PROBE_TRANSIENT_COOLDOWN_S
                    return None

            # 2. 能不能关
            can_off = False
            off_shape: str | None = None
            for cand in off_candidates(cfg.kind):
                spec = ThinkingSpec(mode="off", shape=cand, effort=None, sent_off=True)
                status = await self._probe_once(cfg, choice.model, api_key, spec)
                if status == "ok":
                    can_off = True
                    off_shape = cand
                    break
                if status == "transient":
                    self._cooldown_until[key] = self._clock() + PROBE_TRANSIENT_COOLDOWN_S
                    return None

            # 3. 能不能调强度
            can_effort = False
            if cfg.kind is not ProviderKind.ZHIPU:
                spec = ThinkingSpec(mode="on", shape=on_shape, effort="low", sent_effort=True)
                status = await self._probe_once(cfg, choice.model, api_key, spec)
                if status == "ok":
                    can_effort = True
                elif status == "transient":
                    self._cooldown_until[key] = self._clock() + PROBE_TRANSIENT_COOLDOWN_S
                    return None

            entry: dict[str, Any] = {
                "off": can_off,
                "effort": can_effort,
                "on_shape": on_shape,
                "off_shape": off_shape,
                "checked_at": now_iso(),
            }
            with transaction(self._settings._conn):
                all_caps = dict(self._settings.get("models.thinking_caps") or {})
                all_caps[key] = entry
                self._settings.set("models.thinking_caps", all_caps)
            self._cooldown_until.pop(key, None)
            log_event(log, "model.thinking_caps_probed", provider=cfg.id, model=choice.model,
                      off=can_off, effort=can_effort, on_shape=on_shape)
            try:
                await self._push("settings.changed", {})
            except Exception as exc:
                log_event(log, "model.thinking_push_failed", error_type=type(exc).__name__)
            return entry
        finally:
            if not _already_claimed:
                self._in_flight.discard(key)

    async def _probe_once(self, cfg: ProviderConfig, model_name: str, api_key: str,
                          spec: ThinkingSpec) -> str:
        """发一条极短请求测试一组参数。返回 'ok' | 'rejected' | 'transient'。"""
        from megent.models.gateway import classify, count_input, response_usage, run_attempt

        if self._settings.get("system.paused_all") or self._settings.get("system.quarantine"):
            return "transient"
        hold = None
        try:
            _, _, reserve_max = apply_thinking_to_params(cfg.kind, spec, PROBE_MAX_TOKENS)
            reserve_out = reserve_max or PROBE_MAX_TOKENS
            model = self._factory(cfg, model_name, api_key, max_output_tokens=PROBE_MAX_TOKENS,
                                  thinking_spec=spec)
            messages = [Msg(name="user", role="user", content=[TextBlock(text="1+1=?")])]
            counted = await count_input(model, messages, None, cfg.id)
            if self._settings.get("system.paused_all") or self._settings.get("system.quarantine"):
                return "transient"
            if self._budget is not None:
                hold = self._budget.reserve("probe", cfg.id, counted, reserve_out)
                self._budget.mark_dispatched(hold)
            cause, final, outcome = None, None, "ok"
            try:
                final = await run_attempt(model, messages, None, None, [], [False])
            except asyncio.CancelledError:
                if hold is not None:
                    self._budget.cancel(hold)
                    hold = None
                raise
            except Exception as exc:
                cause = classify(exc).cause
                outcome = "rejected" if is_param_rejection(exc) else "transient"
            if hold is not None:
                in_tok, out_tok = response_usage(final, counted) if final is not None else (0, 0)
                self._budget.record_attempt(
                    hold, job="probe", template_version="thinking_probe", slot=Slot.WORK.value,
                    provider=cfg.id, model=model_name, input_tokens=in_tok, output_tokens=out_tok,
                    cause=cause,
                )
                hold = None
            return outcome
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if hold is not None:
                self._budget.release(hold)
            log_event(log, "model.thinking_probe_error", provider=cfg.id, model=model_name,
                      error_type=type(exc).__name__)
            return "transient"
