"""调度第 2 版（第 7.2 节）：两个普通名额，加一个留给你当场派的活、插话和回答的名额。"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Literal

from megent.harness import limits
from megent.logs import log_event
from megent.tasks.store import Origin, Task, TaskState, TaskStore

log = logging.getLogger("megent.scheduler")

Lane = Literal["work", "reserved"]
IDLE_POLL_S = limits.IDLE_POLL_S


def may_use_reserved(task: Task) -> bool:
    """你本人推动的（你派的、你插话的、你回答了问题卡/说了"继续"=2）能占留给你的名额；
    服务重启后自动接着做的（1）只排在前面，不占。"""
    return task.origin in (Origin.USER, Origin.FOLLOWUP) or task.resume_priority >= 2


class LaneScheduler:
    def __init__(self, tasks: TaskStore, settings, run_one: Callable[[Task, Lane], Awaitable[object]],
                 work_lanes: int = limits.WORK_LANES, reserved_lanes: int = limits.RESERVED_LANES,
                 on_error: Callable[[str, BaseException], Awaitable[bool]] | None = None,
                 held: Callable[[str], bool] = lambda tid: False):
        self._tasks, self._settings, self._run_one = tasks, settings, run_one
        self._held = held                 # 为真的任务先不排（例如正在撤回它的文件改动）
        self._work_lanes, self._reserved_lanes, self._on_error = work_lanes, reserved_lanes, on_error
        self.running: dict[str, Lane] = {}
        self._skip: set[str] = set()
        self._jobs: set[asyncio.Task] = set()

    def _used(self, lane: Lane) -> int:
        return sum(1 for v in self.running.values() if v == lane)

    def pick(self) -> tuple[Task, Lane] | None:
        if self._settings.get("system.quarantine") or self._settings.get("system.paused_all"):
            return None
        work_free = self._used("work") < self._work_lanes
        reserved_free = self._used("reserved") < self._reserved_lanes
        if not work_free and not reserved_free:
            return None
        for task in self._tasks.queued():
            if task.id in self.running or task.id in self._skip or self._held(task.id):
                continue
            if work_free:
                return task, "work"
            if reserved_free and may_use_reserved(task):
                return task, "reserved"
        return None

    async def run_forever(self, wakeup: asyncio.Event) -> None:
        try:
            await self._loop(wakeup)
        except asyncio.CancelledError:
            # 关闭时：先把在做的任务取消并等它们收尾（停容器、杀 agent、记运行结束），再往外抛
            jobs = list(self._jobs)
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            raise

    async def _loop(self, wakeup: asyncio.Event) -> None:
        while True:
            wakeup.clear()
            picked = self.pick()
            if picked is None:
                try:
                    await asyncio.wait_for(wakeup.wait(), IDLE_POLL_S)
                except TimeoutError:
                    pass
                continue
            task, lane = picked
            self.running[task.id] = lane          # create_task 之前登记，免得同一个任务被拿两次
            job = asyncio.create_task(self._run(task, lane, wakeup))
            self._jobs.add(job)
            job.add_done_callback(self._jobs.discard)

    async def _run(self, task: Task, lane: Lane, wakeup: asyncio.Event) -> None:
        try:
            await self._run_one(task, lane)
        except Exception as e:      # CancelledError 不在这里：控制服务在关闭，由 Resumer.continue_interrupted 处理
            log_event(log, "runner.error", task_id=task.id, error_type=type(e).__name__)
            recorded = await self._on_error(task.id, e) if self._on_error is not None else False
            if not recorded:
                try:
                    still_queued = self._tasks.get(task.id).state is TaskState.QUEUED
                except Exception:
                    still_queued = True
                if still_queued:
                    self._skip.add(task.id)
        finally:
            self.running.pop(task.id, None)
            wakeup.set()
