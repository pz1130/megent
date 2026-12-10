"""接手、交还与真人操作时自动让开（设计 §5.9、§5.10）。"""
from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Awaitable, Callable
from typing import Any

from megent.computer.api import ComputerApi, HelperError
from megent.computer.hold import ComputerHold
from megent.db import transaction
from megent.harness.limits import COMPUTER_HANDBACK_WAIT_S, COMPUTER_HUMAN_GRACE_S
from megent.harness.pause import TAKEOVER_REASON, PauseService
from megent.outbox import Notifier, OutgoingKind
from megent.tasks.store import TaskState, TaskStore


class TakeoverService:
    def __init__(
        self,
        conn: sqlite3.Connection,
        tasks: TaskStore,
        pause: PauseService,
        hold: ComputerHold,
        notifier: Notifier,
        executors: list[Any],
        api: ComputerApi,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.conn = conn
        self.tasks = tasks
        self.pause = pause
        self.hold = hold
        self.notifier = notifier
        self.executors = list(executors)
        self.api = api
        self.sleep = sleep
        self.clock = clock
        self._lock = asyncio.Lock()

    async def _enter(self, task_id: str | None, by: str, notice_key: str) -> str:
        r = self.hold.row()
        tid = task_id if task_id is not None else (r.task_id if r.state in ("held", "takeover") else None)
        if not tid:
            return "computer.nothing_to_handback"
        if not await self.hold.enter_takeover(tid):
            return "computer.nothing_to_handback"
        with transaction(self.conn):
            task = self.tasks.get(tid)
            if task and not task.pause_reason:
                self.pause.pause_in_txn(tid, by=by, reason=TAKEOVER_REASON)
            oid = self.notifier.enqueue(None, OutgoingKind.TEXT, {"text_key": notice_key, "params": {}})
        await self.notifier.announce(oid)
        return notice_key

    async def takeover(self, task_id: str | None, by: str) -> str:
        """用户主动接手：撤销令牌、以接手原因暂停任务并通知。"""
        return await self._enter(task_id, by=by, notice_key="computer.taken_over")

    async def auto(self, task_id: str) -> None:
        """检测到真人输入自动让开；交还中（handing_back）不触发。"""
        if self.hold.row().state == "handing_back":
            return
        await self._enter(task_id, by="system", notice_key="computer.human_seen")

    async def handback(self, task_id: str | None) -> str:
        """用户交还电脑：发新令牌、等停手、先执行已批动作、再解除接手暂停并唤醒。"""
        async with self._lock:
            r = self.hold.row()
            tid = task_id if task_id is not None else (r.task_id if r.state == "takeover" else None)
            if not tid:
                return "computer.nothing_to_handback"
            if self.pause.is_paused_all():
                return "task.continue_blocked_all"

            tok = await self.hold.begin_handback(tid)
            if not tok:
                return "computer.nothing_to_handback"

            async def interrupted() -> str | None:
                if self.pause.is_paused_all():
                    await self.hold.abort_handback(tid)
                    return "task.continue_blocked_all"
                if self.hold.token(tid) != tok:
                    return "computer.handback_still_active"
                task = self.tasks.get(tid)
                if task is None or task.state != TaskState.PAUSED or task.pause_reason != TAKEOVER_REASON:
                    await self.hold.abort_handback(tid)
                    return "computer.nothing_to_handback"
                return None

            deadline = float(self.clock()) + COMPUTER_HANDBACK_WAIT_S
            while True:
                try:
                    idle = await self.api.human_idle()
                except HelperError:
                    await self.hold.abort_handback(tid)
                    return "computer.helper_down"
                if reason := await interrupted():
                    return reason
                if idle >= COMPUTER_HUMAN_GRACE_S:
                    break
                if float(self.clock()) >= deadline:
                    await self.hold.abort_handback(tid)
                    return "computer.handback_still_active"
                await self.sleep(0.5)

            for ex in self.executors:
                await ex.run_task(tid)
                if reason := await interrupted():
                    return reason

            if not await self.hold.finish_handback(tid):
                return "computer.handback_still_active"
            with transaction(self.conn):
                if self.pause.is_paused_all() or not self.pause.end_takeover_in_txn(tid):
                    return "computer.nothing_to_handback"
                oid = self.notifier.enqueue(
                    None, OutgoingKind.TEXT, {"text_key": "computer.handed_back", "params": {}}
                )
            self.pause.wake()
            await self.notifier.announce(oid)
            return "computer.handed_back"

    async def expire(self, task_id: str) -> None:
        """接手超 24 小时过期：改回普通暂停并通知用户。"""
        task = self.tasks.get(task_id)
        title = task.title if task is not None else task_id
        with transaction(self.conn):
            self.pause.release_takeover_in_txn(task_id)
            oid = self.notifier.enqueue(
                None,
                OutgoingKind.TEXT,
                {"text_key": "computer.takeover_expired", "params": {"title": title}},
            )
        await self.notifier.announce(oid)
