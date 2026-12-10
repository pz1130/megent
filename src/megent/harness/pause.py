"""Persist global and individual pauses with their user-visible notices."""
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from megent.db import now_iso, transaction
from megent.logs import log_event
from megent.tasks.store import TaskState

log = logging.getLogger(__name__)
TAKEOVER_REASON = "computer_takeover"
USER_REASONS = frozenset({"user"})
ALL_REASONS = frozenset({"pause_all", "budget_exhausted"})
SYSTEM_REASONS = frozenset({"budget_exhausted", "cap_cost", "cap_minutes", "cap_tool_calls",
                            "model_failing", "config_missing"})


@dataclass
class PauseResult:
    changed: bool
    key: str
    oid: int | None
    wake: bool = False
    cleared_all: bool = False


class PauseService:
    def __init__(self, conn, tasks, settings, notifier, wake,
                 on_cap_continue: Callable[[str, float | None], None] | None = None):
        self.conn, self.tasks, self.settings = conn, tasks, settings
        self.notifier, self.wake = notifier, wake
        self._on_cap_continue = on_cap_continue
        self.after_continue_all: Callable[[], Awaitable[Any]] | None = None

    @property
    def on_cap_continue(self):
        return self._on_cap_continue

    @on_cap_continue.setter
    def on_cap_continue(self, callback):
        self._on_cap_continue = callback

    def is_paused_all(self) -> bool:
        return bool(self.settings.get("system.paused_all"))

    def pause_in_txn(self, task_id: str, *, by: str, reason: str) -> bool:
        return self.tasks.pause(task_id, by, reason)

    def end_takeover_in_txn(self, task_id: str) -> bool:
        task = self.tasks.get(task_id)
        if task is not None and task.state is TaskState.PAUSED and task.pause_reason == TAKEOVER_REASON:
            self.tasks.unpause(task_id)
            return True
        return False

    def release_takeover_in_txn(self, task_id: str) -> bool:
        task = self.tasks.get(task_id)
        if task is not None and task.state is TaskState.PAUSED and task.pause_reason == TAKEOVER_REASON:
            self.conn.execute("UPDATE tasks SET pause_reason='user' WHERE id=?", (task_id,))
            return True
        return False

    def _notice(self, key, **params):
        return self.notifier.enqueue(None, "text", {"text_key": key, "params": params})

    def _resume(self, task, cap):
        if self.on_cap_continue:
            self.on_cap_continue(task.id, cap)
        self.tasks.unpause(task.id)

    def apply_in_txn(self, command, task_id=None, *, cap=None, by="user", reason=None):
        global_pause = self.settings.get("system.paused_all")
        if command == "pause":
            if task_id is not None:
                changed = self.pause_in_txn(task_id, by=by, reason=reason or "user")
                key = "task.paused.user"
                oid = self._notice(key, title=self.tasks.get(task_id).title) if by == "user" and changed else None
                return PauseResult(changed, key, oid)
            reason = reason or "pause_all"
            if not global_pause or reason == "budget_exhausted":
                self.settings.set("system.paused_all", {"by": by, "reason": reason, "at": now_iso()})
            for task in self.tasks.active():
                if task.state is not TaskState.PAUSED:
                    self.pause_in_txn(task.id, by=by, reason=reason)
            key = "task.paused.all"
            return PauseResult(True, key, self._notice(key) if by == "user" else None)
        if task_id is not None:
            task = self.tasks.get(task_id)
            if global_pause:
                key = "task.continue_blocked_all"
            elif task.state is TaskState.PAUSED and task.pause_reason == TAKEOVER_REASON:
                key = "computer.use_handback"
            elif task.state is TaskState.PAUSED:
                self._resume(task, cap)
                return PauseResult(True, "task.continued", self._notice("task.continued", title=task.title), True)
            else:
                key = "task.nothing_paused"
            return PauseResult(False, key, self._notice(key, title=task.title))
        if global_pause:
            self.settings.set("system.paused_all", None)
        paused = self.tasks.paused()
        targets = [t for t in paused if t.pause_reason in ALL_REASONS | SYSTEM_REASONS]
        if not targets and not global_pause:
            individual = [t for t in paused if t.pause_reason in USER_REASONS]
            if len(individual) == 1:
                targets = individual
        for task in targets:
            self._resume(task, cap)
        changed = bool(global_pause or targets)
        key = "task.continued.all" if changed else "task.nothing_paused"
        return PauseResult(changed, key, self._notice(key), True, bool(global_pause))

    async def after_commit(self, result):
        if result.wake:
            self.wake()
        if result.cleared_all and self.after_continue_all:
            try:
                await self.after_continue_all()
            except Exception as exc:
                log_event(log, "pause.after_continue_failed", error_type=type(exc).__name__)

    async def _apply(self, command, task_id=None, **kwargs):
        with transaction(self.conn):
            result = self.apply_in_txn(command, task_id, **kwargs)
        if result.oid is not None:
            await self.notifier.announce(result.oid)
        await self.after_commit(result)
        return result

    async def pause_task(self, task_id, by="user", reason="user") -> bool:
        return (await self._apply("pause", task_id, by=by, reason=reason)).changed

    async def pause_all(self, by="user", reason="pause_all") -> None:
        await self._apply("pause", by=by, reason=reason)

    async def continue_all(self, cap: float | None = None) -> str:
        return (await self._apply("continue", cap=cap)).key

    async def continue_task(self, task_id, cap: float | None = None) -> bool:
        return (await self._apply("continue", task_id, cap=cap)).changed
