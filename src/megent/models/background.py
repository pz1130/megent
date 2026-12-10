"""后台模型调用（第 7.6、7.12、8.6 节）：记忆服务用固定模板、经后台位置调模型。

和 agent 任务的模型网关共用 run_attempt 和重试规则，但不起 agent、不进对话历史。每次调用（成败都）
记一行 model_calls，只记编号、模板、模型、用量，不记正文。cancel_job 取消在跑的调用；
spent/cost 按 models.prices 估费（没填单价就只报 token）。
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import jsonschema
from agentscope.message import Msg, TextBlock
from agentscope.model import FinishedReason

from megent.prompts import builtin
from megent.db import now_iso, transaction
from megent.harness.budget import Budget
from megent.harness.limits import BG_BACKOFF_S, BG_GAVE_UP_SHOWN_S, BG_GIVE_UP_ROUNDS, BG_GIVE_UP_WAIT_S
from megent.i18n import fmt_number, t
from megent.keychain import KeychainLocked
from megent.models.catalog import Slot, SlotChoice, build_model, load_providers, slot_choice
from megent.models.gateway import (RETRY_DELAYS, SERVER_WAIT_CAP_S, Fatal, ModelFatal, ModelUnavailable,
                                   Retryable, _StreamBroken, _check_cancel, classify, count_input,
                                   format_error_detail, redact_messages, response_usage, run_attempt)
from megent.secrets.redact import Redactor


@dataclass(frozen=True)
class BgResult:
    text: str
    input_tokens: int
    output_tokens: int
    provider: str
    model: str
    _sent: tuple[str, str] | None = field(default=None, repr=False, compare=False)


class BadModelOutput(Exception):
    pass


class BgBackoff(ModelUnavailable):
    """这件后台活最近连续出错，还没到再试的时候：这次没调模型。wait_s 是还要等几秒。"""

    def __init__(self, job: str, wait_s: float, rounds: int):
        super().__init__(cause="backoff", text_key="bg.backoff",
                         params={"minutes": max(1, round(wait_s / 60))})
        self.job, self.wait_s, self.rounds = job, wait_s, rounds


# 一轮最多几次请求（第一次 + RETRY_DELAYS 次重试）：按请求数折成"出错了几轮"
CALLS_PER_ROUND = len(RETRY_DELAYS) + 1
# 你当场点的（设置里的"测一下模型"、考题评测）不限：你改好设置马上要能再试
_NOT_THROTTLED = ("probe", "bench:")
# 没真打到模型服务、或是你取消的：不算出错
_NOT_FAILURES = ("cancelled_before_dispatch", "cancelled_unknown", "crash_before_dispatch", "paused")


# 首页提示里写得出名字的后台活（model_calls.job 的前缀）；别的都叫"其他后台活"
_KINDS = ("task_summary", "extract", "tidy", "task_profile", "route", "habit_observe", "habit_propose", "copyme",
          "schedule")


def _epoch(at: str) -> float:
    from datetime import datetime
    return datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp()


def failure_streak(conn: sqlite3.Connection, job: str) -> tuple[int, str | None]:
    """这件后台活上次成功以后连续出错的请求数，和最后一次出错的时刻。"""
    ph = ",".join("?" * len(_NOT_FAILURES))
    n, last = conn.execute(
        f"SELECT COUNT(*), MAX(at) FROM model_calls WHERE job=? AND ok=0 AND COALESCE(cause,'') NOT IN ({ph}) "
        "AND id > COALESCE((SELECT MAX(id) FROM model_calls WHERE job=? AND ok=1), 0)",
        (job, *_NOT_FAILURES, job)).fetchone()
    return n, last


def _rounds(n: int) -> int:
    return -(-n // CALLS_PER_ROUND)


def backoff_wait(conn: sqlite3.Connection, job: str, now: float) -> tuple[float, int] | None:
    """还要等几秒才能再调这件后台活（和它已经出错了几轮）；不用等时 None。"""
    if job.startswith(_NOT_THROTTLED):
        return None
    n, last = failure_streak(conn, job)
    if not n or last is None:
        return None
    rounds = _rounds(n)
    wait = BG_GIVE_UP_WAIT_S if rounds >= BG_GIVE_UP_ROUNDS else BG_BACKOFF_S[min(rounds, len(BG_BACKOFF_S)) - 1]
    left = _epoch(last) + wait - now
    return (left, rounds) if left > 0 else None


def gave_up_jobs(conn: sqlite3.Connection, now: float) -> list[str]:
    """出错满 BG_GIVE_UP_ROUNDS 轮、停下了的后台活（最近 BG_GAVE_UP_SHOWN_S 内还出过错的）。"""
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - BG_GAVE_UP_SHOWN_S))
    jobs = [r[0] for r in conn.execute(
        "SELECT DISTINCT job FROM model_calls WHERE ok=0 AND at >= ? ORDER BY job", (since,))]
    # "task:…" 是干活的模型调用（不走这里，出错时任务自己暂停），不算后台活
    return [j for j in jobs if not j.startswith((*_NOT_THROTTLED, "task:"))
            and _rounds(failure_streak(conn, j)[0]) >= BG_GIVE_UP_ROUNDS]


def bg_health_problems(conn: sqlite3.Connection, now: float | None = None) -> list[dict]:
    jobs = gave_up_jobs(conn, time.time() if now is None else now)
    if not jobs:
        return []
    kinds = sorted({k if k in _KINDS else "other" for k in (j.split(":", 1)[0] for j in jobs)})
    what = t("bg.kind_sep").join(t(f"bg.kind.{k}") for k in kinds)
    return [{"text_key": "health.bg_gave_up", "params": {"count": len(jobs), "what": what}}]


@dataclass(frozen=True)
class Spend:
    input_tokens: int
    output_tokens: int
    cost: float | None
    currency: str | None


def cost_of(settings, provider: str, input_tokens: int, output_tokens: int) -> tuple[float, str] | None:
    prices = settings.get("models.prices")
    p = prices.get(provider)
    if not p:
        return None
    cost = input_tokens / 1e6 * p["input_per_mtok"] + output_tokens / 1e6 * p["output_per_mtok"]
    return cost, p["currency"]


def spent_for(conn: sqlite3.Connection, settings, prefix: str) -> Spend:
    rows = conn.execute(
        "SELECT provider, SUM(input_tokens), SUM(output_tokens) FROM model_calls WHERE instr(job, ?)=1 "
        "GROUP BY provider", (prefix,)).fetchall()
    total_in = total_out = 0
    cost = 0.0
    currency: str | None = None
    priced = True
    for provider, in_tok, out_tok in rows:
        in_tok, out_tok = in_tok or 0, out_tok or 0
        total_in += in_tok
        total_out += out_tok
        c = cost_of(settings, provider, in_tok, out_tok) if provider is not None else None
        if c is None:
            priced = False
        else:
            amount, cur = c
            if currency is None:
                currency = cur
            elif currency != cur:
                priced = False
            cost += amount
    if not priced or not rows:
        return Spend(total_in, total_out, None, None)
    return Spend(total_in, total_out, cost, currency)


def format_cost(spend: Spend) -> str:
    if spend.cost is not None and spend.currency is not None:
        return t("cost.money", amount=fmt_number(spend.cost, decimals=2), currency=spend.currency)
    return t("cost.tokens_only", tokens=fmt_number(spend.input_tokens + spend.output_tokens))


def _strip_fences(text: str) -> str:
    s = text.strip()
    if s.startswith("```"):
        s = s[3:]
        if s[:4].lower() == "json":
            s = s[4:]
        if s.endswith("```"):
            s = s[:-3]
    return s.strip()


class BackgroundModel:
    def __init__(self, conn, settings, keychain, redactor: Redactor, model_factory=build_model,
                 sleep: Callable = asyncio.sleep, *, budget: Budget | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._conn = conn
        self._settings = settings
        self._keychain = keychain
        self._redactor = redactor
        self._factory = model_factory
        self._sleep = sleep
        self._budget = budget
        self._inflight: dict[str, set[asyncio.Task]] = {}

    async def complete(self, job: str, template_version: str, system: str, user: str,
                       slot: Slot = Slot.BACKGROUND, *, model_override: dict | None = None,
                       before_call: Callable[[], None] | None = None) -> BgResult:
        self._check_dispatch(before_call)
        waiting = backoff_wait(self._conn, job, self._clock())
        if waiting is not None:
            raise BgBackoff(job, *waiting)
        me = asyncio.current_task()
        if me is not None:
            self._inflight.setdefault(job, set()).add(me)
        try:
            return await self._complete(job, template_version, system, user, slot, model_override, before_call)
        finally:
            group = self._inflight.get(job)
            if group is not None and me is not None:
                group.discard(me)
                if not group:
                    del self._inflight[job]

    def _check_paused(self):
        if self._settings.get("system.paused_all"):
            raise ModelUnavailable(cause="paused", text_key="task.paused.all", params={})

    def _check_dispatch(self, before_call: Callable[[], None] | None) -> None:
        self._check_paused()
        _check_cancel()
        if before_call is not None:
            before_call()

    async def _resolve(self, slot: Slot, model_override: dict | None = None):
        choice = (SlotChoice(model_override["provider"], model_override["model"])
                  if model_override is not None else slot_choice(self._settings, slot))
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

    async def _complete(self, job, template_version, system, user, slot, model_override, before_call) -> BgResult:
        cfg, model_name, key = await self._resolve(slot, model_override)
        messages = [Msg(name="system", role="system", content=[TextBlock(text=system)]),
                    Msg(name="user", role="user", content=[TextBlock(text=user)])]
        messages = redact_messages(self._redactor, messages)
        model = self._factory(cfg, model_name, key, max_output_tokens=cfg.max_output_tokens)
        attempt = 0
        while True:
            self._check_dispatch(before_call)
            received: list[str] = []
            streaming = [False]
            failure: Retryable | Fatal | None = None
            final = None
            hold = None
            counted_input = 0
            if self._budget is not None:
                counted_input = await count_input(model, messages, None, cfg.id)
                self._check_dispatch(before_call)
                hold = self._budget.reserve(f"bg:{job}", cfg.id, counted_input, cfg.max_output_tokens)
            try:
                if hold is not None:
                    self._budget.mark_dispatched(hold)
                raw_exc: Exception | None = None
                try:
                    final = await run_attempt(model, messages, None, None, received, streaming)
                except _StreamBroken:
                    failure = Retryable(None, "stream_interrupted")
                except Exception as exc:
                    _check_cancel()
                    raw_exc = exc
                    failure = classify(exc)
                _check_cancel()
                if final is not None and final.finished_reason == FinishedReason.INTERRUPTED:
                    failure, final = Retryable(None, "stream_interrupted"), None
            except asyncio.CancelledError:
                if hold is not None:
                    self._budget.cancel(hold, job=job)
                raise
            ok = failure is None
            cause = None if ok else failure.cause
            if hold is not None:
                in_tok, out_tok = response_usage(final, counted_input) if ok else (0, 0)
                self._budget.record_attempt(hold, job=job, template_version=template_version, slot=slot.value,
                                            provider=cfg.id, model=model_name,
                                            input_tokens=in_tok, output_tokens=out_tok, cause=cause)
            else:
                usage = getattr(final, "usage", None) if ok else None
                in_tok = getattr(usage, "input_tokens", 0) or 0
                out_tok = getattr(usage, "output_tokens", 0) or 0
                self._log_call(job, template_version, slot, cfg.id, model_name, in_tok, out_tok, ok, cause)
            if ok:
                _check_cancel()
                text = "".join(b.text for b in final.content if isinstance(b, TextBlock))
                return BgResult(text, in_tok, out_tok, cfg.id, model_name,
                                (messages[0].content[0].text, messages[1].content[0].text))
            reason_detail = format_error_detail(raw_exc, cause=failure.cause, redactor=self._redactor)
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

    async def complete_json(self, job: str, template_version: str, system: str, user: str, schema: dict,
                            slot: Slot = Slot.BACKGROUND, *,
                            model_override: dict | None = None,
                            before_call: Callable[[], None] | None = None) -> tuple[dict, BgResult]:
        from megent.eval.bg_bench import forget_epoch, store_sample

        sample = not (job.startswith("bench:") or template_version.startswith(("exam-", "exam_", "bg-judge-")))
        epoch = forget_epoch(self._conn) if sample else None
        kwargs = {}
        if model_override is not None:
            kwargs["model_override"] = model_override
        if before_call is not None:
            kwargs["before_call"] = before_call
        for i in range(2):
            u = user if i == 0 else user + "\n\n" + builtin.JSON_RETRY
            res = await self.complete(job, template_version, system, u, slot, **kwargs)
            try:
                data = json.loads(_strip_fences(res.text))
                jsonschema.validate(data, schema)
            except (ValueError, jsonschema.ValidationError):
                continue
            if epoch is not None and res._sent is not None:
                store_sample(self._conn, epoch, template_version, *res._sent, schema)
            return data, res
        raise BadModelOutput(job)

    def cancel_job(self, prefix: str) -> int:
        n = 0
        for job, group in list(self._inflight.items()):
            if not job.startswith(prefix):
                continue
            for task in list(group):
                if not task.done() and task.cancelling() == 0:
                    task.cancel()
                    n += 1
        return n

    def spent(self, prefix: str) -> Spend:
        return spent_for(self._conn, self._settings, prefix)

    def _log_call(self, job, template_version, slot, provider, model, in_tok, out_tok, ok, cause) -> None:
        with transaction(self._conn):
            self._conn.execute(
                "INSERT INTO model_calls (job, template_version, slot, provider, model, input_tokens, "
                "output_tokens, ok, cause, at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (job, template_version, str(slot), provider, model, in_tok, out_tok, int(ok), cause,
                 now_iso()))
