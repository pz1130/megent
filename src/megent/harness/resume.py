"""停下以后接着做（第 7.2、7.9 节）：控制服务重启或关闭时，做到一半的任务回到排队，带一条恢复说明。"""
from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable, Iterable

from megent.db import transaction
from megent.harness.calls import drop_bg_job_refs
from megent.history.store import EntryKind, HistoryStore
from megent.logs import log_event
from megent.tasks.store import TaskState, TaskStore

log = logging.getLogger("megent.resume")

# 给模型看的，不进翻译文件
from megent.prompts import builtin
from megent.prompts.builtin import NOTE_RECOVERY as RECOVERY_NOTE

WHY_RESTART = "控制服务重启"
_VERIFY_FAILED = "对外动作的核查没有完成，结果还不确定，不要自行重做"


class Resumer:
    def __init__(self, conn: sqlite3.Connection, tasks: TaskStore, history: HistoryStore,
                 current_step: Callable[[str], str | None] = lambda tid: None,
                 verify: Callable[[str], Awaitable[list[str]]] | None = None,
                 skip: Callable[[], Iterable[str]] = tuple):
        self._conn, self._tasks, self._history = conn, tasks, history
        self._current_step, self._verify = current_step, verify
        self._skip = skip

    async def continue_interrupted(self, why: str) -> list[str]:
        crashed = why == WHY_RESTART
        self._tasks.close_open_runs("crashed" if crashed else "restart", at_last_seen=crashed)
        if crashed:
            # 崩溃时还在执行的工具调用：没有结果、也不会再有，删掉（指向它们的后台作业置空），一个事务。
            # 只在重启时做：关闭时可能还有调用在收尾，它们被取消时会自己 discard。
            with transaction(self._conn):
                drop_bg_job_refs(self._conn, "outcome = 'running'")
                self._conn.execute("DELETE FROM tool_calls WHERE outcome = 'running'")
        at = time.strftime("%m-%d %H:%M", time.localtime())
        skip_ids = set(self._skip())
        done: list[str] = []
        for task in self._tasks.interrupted():
            if task.id in skip_ids:
                log_event(log, "resume.skipped_unclean", task_id=task.id, why=why)
                continue
            lines: list[str] = []
            if self._verify is not None:
                with transaction(self._conn):
                    self._tasks.invalidate(task.id)
                    if task.state is TaskState.RUNNING:
                        self._tasks.transition(task.id, TaskState.VERIFYING, "verify")
                try:
                    lines = await self._verify(task.id)
                except Exception as exc:
                    log_event(log, "resume.verification_failed", task_id=task.id, error_type=type(exc).__name__)
                    lines = [_VERIFY_FAILED]
                if self._tasks.get(task.id).state is not TaskState.VERIFYING:
                    continue
            checks = "；".join(lines) + "。" if lines else ""
            step = self._current_step(task.id) or "（没有计划）"
            cfg = self._tasks.config(task.id)
            text = builtin.NOTE_RECOVERY.format(at=at, why=why, step=step, checks=checks)
            with transaction(self._conn):
                self._history.append(cfg.session_id, EntryKind.SYSTEM_NOTE,
                                     {"text": text}, role="system")
                if self._tasks.get(task.id).state is TaskState.VERIFYING:
                    if self._verify is None:
                        self._tasks.invalidate(task.id)
                    self._tasks.transition(task.id, TaskState.QUEUED, "resume")
                else:
                    self._tasks.park(task.id, TaskState.QUEUED, "resume")
                self._tasks.set_priority(task.id, 1)
            log_event(log, "resume.queued", task_id=task.id, why=why)
            done.append(task.id)
        return done
