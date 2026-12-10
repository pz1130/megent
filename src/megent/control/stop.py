""""停"（第 7.9 节）：先落库、再清理；全部确认清干净了才说"已全部停下"。

任务以外要停的（首次导入，阶段 1 Task 21）经 extra_stoppers 接进来：每个返回还要确认停掉的
[(键, 沙箱)]，和任务的容器一起登记、清理、每 10 秒重试，清干净了才算"已全部停下"。

凡是等容器或进程确认没了的地方，一律经 confirm_within(…, confirm_timeout_s, …)：容器服务没响应时
"停"不会卡住，照常说"还没确认停下"，没清掉的留在清单里，每 10 秒再试。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from megent.control.stop_record import finish_stop, record_stop, stop_targets, unfinished_stops
from megent.db import transaction
from megent.logs import log_event
from megent.outbox import OutgoingKind
from megent.hostrun.backend import confirm_within

log = logging.getLogger("megent.stop")

STOP_WAIT_S = 3.0      # "停"那一下等 run_one 收尾的时间
RETRY_WAIT_S = 0.5     # 每 10 秒重试时等 run_one 收尾的时间


@dataclass(frozen=True)
class StopReport:
    requested_at: float
    confirmed_at: float
    task_ids: list[str]
    unconfirmed: list[str]
    voided_actions: int = 0


@dataclass(frozen=True)
class Leftover:
    handle: Any          # AgentHandle | None
    sandbox: Any         # HostTaskSandbox | None
    source: str          # "stop" | "finish"


class StopController:
    def __init__(self, tasks, runner, supervisor, cards, notifier, model_gw=None, janitor=None,
                 clock: Callable[[], float] = time.time, retry_s: float = 10.0, confirm_timeout_s: float = 20.0,
                 extra_stoppers: list[Callable[[], Awaitable[list[tuple[str, object]]]]] = [],
                 payloads=None):
        self._tasks, self._runner, self._supervisor = tasks, runner, supervisor
        self._cards, self._notifier, self._model_gw, self._janitor = cards, notifier, model_gw, janitor
        self._clock, self.retry_s, self.confirm_timeout_s = clock, retry_s, confirm_timeout_s
        self.inbox = None
        self.on_committed_stop: Callable[[list[str], bool], Awaitable[None]] | None = None
        self._payloads = payloads
        self.leftovers: dict[str, Leftover] = {}
        self.pending_requests: dict[int, list[str]] = {}
        self._collecting: set[int] = set()
        self.open_requests: dict[int, set[str]] = {}
        self._open_voided_actions: dict[int, int] = {}
        self._startup_cleanup: Callable[[], Awaitable[bool]] | None = None
        self._background: set[asyncio.Task] = set()
        self._extra_stoppers = list(extra_stoppers)

    @property
    def _conn(self):
        return self._tasks.conn

    # ---- 还剩多少没清干净 ----

    def _pending_count(self) -> int:
        return sum(len(ids) for ids in self.pending_requests.values())

    def outstanding(self) -> int:
        return len(self.leftovers) + self._pending_count() + (1 if self._startup_cleanup is not None else 0)

    def all_clear(self) -> bool:
        return self.outstanding() == 0

    def health_problem(self) -> dict | None:
        if self.leftovers or self.pending_requests:
            return {"text_key": "health.stop_incomplete",
                    "params": {"left": len(self.leftovers) + self._pending_count()}}
        if self._startup_cleanup is not None:
            return {"text_key": "health.old_procs", "params": {}}
        return None

    # ---- 说话：同步入箱，推送在后台，不等 ----

    def _say(self, text_key: str, **params) -> None:
        oid = self._notifier.enqueue(None, OutgoingKind.TEXT, {"text_key": text_key, "params": params})
        t = asyncio.create_task(self._notifier.announce(oid))
        self._background.add(t)
        t.add_done_callback(self._background.discard)

    def _request_voids(self, request_id: int) -> tuple[list[str], int]:
        row = self._conn.execute(
            "SELECT voided_cards, voided_actions FROM stop_requests WHERE id=?",
            (request_id,),
        ).fetchone()
        if row is None:
            return [], 0
        return list(json.loads(row[0] or "[]")), int(row[1] or 0)

    def _settle(self) -> bool:
        """全部清干净、又有还没说"已全部停下"的请求：说一条，并把这些请求都记成做完。"""
        settled = False
        for rid, ids in list(self.open_requests.items()):
            via, voided_actions = self._conn.execute(
                "SELECT via, voided_actions FROM stop_requests WHERE id=?",
                (rid,),
            ).fetchone()
            voided_actions = int(voided_actions or self._open_voided_actions.get(rid, 0))
            if via.startswith("single:") and rid not in self.pending_requests and not ids.intersection(self.leftovers):
                with transaction(self._conn):
                    for tid in ids:
                        self._say("stop.one_confirmed", title=self._tasks.get(tid).title)
                    if not ids and voided_actions > 0:
                        self._say("task.stopped_actions", n=voided_actions)
                    finish_stop(self._conn, rid)
                del self.open_requests[rid]
                self._open_voided_actions.pop(rid, None)
                settled = True
        if self._collecting or not self.all_clear() or not self.open_requests:
            return settled
        requests, self.open_requests = self.open_requests, {}
        count = len(set().union(*requests.values()))
        self._say("stop.confirmed", count=count)
        for rid in requests:
            self._open_voided_actions.pop(rid, None)
            finish_stop(self._conn, rid)
        return True

    def _say_not_yet(self, ids) -> None:
        if ids:
            self._say("stop.incomplete", count=len(ids), left=self.outstanding())
        else:
            self._say("stop.still_cleaning", left=self.outstanding())

    # ---- 登记 ----

    def _register(self, task_id: str, handle, sandbox, source: str) -> None:
        old = self.leftovers.get(task_id)
        if old is None:
            self.leftovers[task_id] = Leftover(handle, sandbox, source)
        else:
            self.leftovers[task_id] = Leftover(old.handle or handle, old.sandbox or sandbox, old.source)

    def adopt(self, task_id: str, handle, sandbox) -> None:
        """别处没清干净的进程或容器收进来；已经有了就合并（换成新对象，正在跑的 _clean 不会移除它）。"""
        self._register(task_id, handle, sandbox, "finish")

    def adopt_startup_cleanup(self, cleanup: Callable[[], Awaitable[bool]]) -> None:
        self._startup_cleanup = cleanup

    # ---- 任务以外要停的 ----

    async def _run_extra(self, i: int) -> list[str]:
        """调第 i 个 extra_stopper，把它交回的 (键, 沙箱) 登记成待清理，返回这些键。
        它自己抛了异常：留一个 "extra:<i>" 的空项，这次"停"不算确认，下次重试时再调一遍。"""
        marker = f"extra:{i}"
        try:
            items = await self._extra_stoppers[i]()
        except Exception as e:
            log_event(log, "stop.extra_failed", stopper=i, error_type=type(e).__name__)
            self.leftovers[marker] = Leftover(None, None, "stop")
            return []
        self.leftovers.pop(marker, None)
        keys = []
        for key, sandbox in items:
            self._register(key, None, sandbox, "stop")
            keys.append(key)
        return keys

    # ---- 清理 ----

    async def _clean(self, task_id: str, item: Leftover, wait_s: float) -> bool:
        async def kill() -> bool:
            if item.handle is None:
                return True
            return await confirm_within(self._supervisor.kill(item.handle), self.confirm_timeout_s, "agent.kill")

        async def stop_sandbox() -> bool:
            if item.sandbox is None:
                return True
            return await confirm_within(item.sandbox.stop(), self.confirm_timeout_s, "sandbox.stop")

        killed, stopped = await asyncio.gather(kill(), stop_sandbox(), return_exceptions=True)
        settled = await self._runner.wait_finished(task_id, timeout_s=wait_s)
        if killed is True and stopped is True and settled and self.leftovers.get(task_id) is item:
            del self.leftovers[task_id]
            return True
        return False

    async def stop_all(self, via: str, request_id: int | None = None, feishu_ms: int | None = None) -> StopReport:
        if request_id is None:
            request_id = record_stop(self._tasks, via, feishu_ms=feishu_ms)
        return await self._clean_request(request_id, via, single=False)

    def record_task_in_txn(self, task_id, via):
        with transaction(self._conn):
            rid = record_stop(self._tasks, via, task_id=task_id)
            if self.inbox is not None:
                self.inbox.on_task_cancelled(task_id)
        return rid

    async def stop_task(self, task_id, via: str) -> StopReport:
        return await self.clean_task_request(self.record_task_in_txn(task_id, via), via)

    async def clean_task_request(self, request_id, via):
        return await self._clean_request(request_id, via, single=True)

    async def _clean_request(self, request_id, via, *, single):
        t0 = time.monotonic()
        requested_at = self._clock()
        ids = stop_targets(self._conn, request_id)
        if self.on_committed_stop is not None:
            await self.on_committed_stop(ids, single)
        voided_cards, voided_actions = self._request_voids(request_id)
        self.open_requests[request_id] = set(ids)
        self._open_voided_actions[request_id] = voided_actions
        for tid in ids:
            if self._model_gw is not None:
                self._model_gw.cancel_task(tid)
            self._register(tid, self._runner.handles.get(tid), self._runner.sandboxes.get(tid), "stop")
        extra_keys: list[str] = []
        if not single:
            self._collecting.add(request_id)
            try:
                for i in range(len(self._extra_stoppers)):
                    extra_keys += await self._run_extra(i)
                self._say("stop.requested")
            finally:
                self._collecting.discard(request_id)
        # 3–4.
        try:
            for tid in ids:
                try:
                    await self._cards.void_for_task(tid)
                except Exception as e:
                    log_event(log, "stop.card_void_failed", task_id=tid, error_type=type(e).__name__)
            if voided_cards:
                try:
                    await self._cards.announce_void(voided_cards)
                except Exception as e:
                    log_event(log, "stop.card_void_failed", error_type=type(e).__name__)
            if self._payloads is not None:
                self._payloads.sweep(self._conn)
            await asyncio.gather(*(self._clean(tid, self.leftovers[tid], STOP_WAIT_S)
                                   for tid in [*ids, *extra_keys] if tid in self.leftovers),
                                 return_exceptions=True)
        except Exception as e:
            log_event(log, "stop.error", error_type=type(e).__name__)
        # 5.
        self._settle()
        if request_id in self.open_requests:
            self._say_not_yet(ids)
            log_event(log, "stop.unconfirmed", task_ids=",".join(ids), left=self.outstanding())
        unconfirmed = [tid for tid in ids if tid in self.leftovers]
        if not single:
            unconfirmed.extend(key for key in self.leftovers if key.startswith(("import:", "extra:")))
        log_event(log, "stop.done", via=via, tasks=len(ids), seconds=f"{time.monotonic() - t0:.2f}")
        return StopReport(requested_at, self._clock(), ids, unconfirmed, voided_actions=voided_actions)

    async def retry_cleanup_once(self) -> bool:
        for tid in [k for k in self.leftovers if k.startswith("extra:")]:
            await self._run_extra(int(tid.split(":", 1)[1]))
        for tid, item in list(self.leftovers.items()):
            if tid.startswith("extra:"):
                continue
            try:
                await self._clean(tid, item, RETRY_WAIT_S)
            except Exception as e:
                log_event(log, "stop.retry_error", task_id=tid, error_type=type(e).__name__)
        if self._janitor is not None:
            for rid, ids in list(self.pending_requests.items()):
                if await confirm_within(self._janitor.cleanup_tasks(ids), self.confirm_timeout_s, "janitor.tasks"):
                    self.pending_requests.pop(rid, None)
        if self._startup_cleanup is not None:
            if await confirm_within(self._startup_cleanup(), self.confirm_timeout_s, "janitor.startup"):
                self._startup_cleanup = None
        self._settle()
        return self.all_clear()

    async def resume_unfinished(self, procs_already_clean: bool) -> int:
        """启动时调：上次说了"停"、清理没做完就崩了的，补做。"""
        handled = 0
        for rid in unfinished_stops(self._conn):
            ids = stop_targets(self._conn, rid)
            voided_cards, voided_actions = self._request_voids(rid)
            for tid in ids:
                try:
                    await self._cards.void_for_task(tid)
                except Exception as e:
                    log_event(log, "stop.card_void_failed", task_id=tid, error_type=type(e).__name__)
            if voided_cards:
                try:
                    await self._cards.announce_void(voided_cards)
                except Exception as e:
                    log_event(log, "stop.card_void_failed", error_type=type(e).__name__)
            self.open_requests[rid] = set(ids)
            self._open_voided_actions[rid] = voided_actions
            if not procs_already_clean and ids:
                self.pending_requests[rid] = list(ids)
            handled += 1
        if self._payloads is not None:
            self._payloads.sweep(self._conn)
        self._settle()
        for ids in self.open_requests.values():
            self._say_not_yet(ids)
        if handled:
            log_event(log, "stop.resumed", requests=handled, left=self.outstanding())
        return handled

    async def run_retry_forever(self) -> None:
        while True:
            await asyncio.sleep(self.retry_s)
            if self.leftovers or self.pending_requests or self._startup_cleanup is not None:
                try:
                    await self.retry_cleanup_once()
                except Exception as e:
                    log_event(log, "stop.retry_error", error_type=type(e).__name__)
