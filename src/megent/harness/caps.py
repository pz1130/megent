"""Per-task active-time and tool-call limits. 费用只记账不设上限。"""
from __future__ import annotations

import asyncio
import logging
import math
from weakref import WeakValueDictionary

from megent.db import now_iso, transaction
from megent.harness.limits import CAP_CONTINUE_FACTOR, REMAINING_HINT_STEP, WRAP_UP_AT
from megent.harness.progress import plan_lines
from megent.harness.turns import Parked, StepAdd, is_harness2
from megent.history.store import EntryKind, HistoryStore
from megent.i18n import fmt_number, t
from megent.outbox import OutgoingKind
from megent.tasks.store import TaskState

from megent.prompts import builtin
from megent.prompts.builtin import NOTE_WRAP as WRAP_NOTE
from megent.prompts.builtin import NOTE_REMAINING as REMAINING_NOTE
_CAPS = ("minutes", "tool_calls")
log = logging.getLogger(__name__)


def _format(cap: str, amount: float) -> str:
    return fmt_number(amount, decimals=0 if float(amount).is_integer() else 1)


class CapGuard:
    def __init__(self, conn, tasks, settings, calls, plans, notifier, paths, pause):
        self.conn, self.tasks, self.settings = conn, tasks, settings
        self.calls, self.plans, self.notifier, self.paths, self.pause = calls, plans, notifier, paths, pause
        self.history = HistoryStore(conn, notifier.redactor)
        self._buckets: dict[str, tuple[int, int, int]] = {}
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def limits(self, task_id: str) -> dict:
        return {**self.settings.get("limits.task_default"), **self.tasks.get(task_id).caps}

    def usage(self, task_id: str) -> dict:
        return {"minutes": self.tasks.run_seconds(task_id) / 60, "tool_calls": self.calls.count(task_id)}

    def _event(self, task_id: str, cap: str, limit: float, level: int) -> bool:
        return self.conn.execute(
            "INSERT OR IGNORE INTO cap_events(task_id,cap,limit_value,level,at) VALUES(?,?,?,?,?)",
            (task_id, cap, limit, level, now_iso())).rowcount == 1

    async def check(self, lease) -> None:
        task = self.tasks.get(lease.task_id)
        if not is_harness2(task.prompt_version):
            return
        async with self._lock(task.id):
            self.tasks.validate(lease)
            current = self.tasks.get(task.id)
            if current.state is TaskState.PAUSED:
                raise Parked(current.pause_reason or "paused")
            caps, usage = self.limits(task.id), self.usage(task.id)
            for cap in _CAPS:
                if usage[cap] >= caps[cap]:
                    await self._hit(lease, cap, usage[cap], caps[cap])
                    raise Parked(f"cap_{cap}")

    def _lock(self, task_id: str) -> asyncio.Lock:
        lock = self._locks.get(task_id)
        if lock is None:
            lock = self._locks[task_id] = asyncio.Lock()
        return lock

    async def _hit(self, lease, cap: str, used: float, limit: float) -> None:
        # 撞上限只暂停、说一声：做到一半的文件留在任务里，继续做完再由 Deliver 挑成品交付。
        # 以前会把工作目录整个发出来，查资料抓的网页、中间 json 一下子十几个文件，太乱。
        self.tasks.validate(lease)
        task_id = lease.task_id
        task = self.tasks.get(task_id)
        oid = None
        with transaction(self.conn):
            self.tasks.validate(lease)
            if self.tasks.get(task_id).state is not TaskState.RUNNING:
                return
            first = self._event(task_id, cap, limit, 100)
            self.pause.pause_in_txn(task_id, by="system", reason=f"cap_{cap}")
            if first:
                parts = [{"text_key": "task.system_paused.cap_kept", "params": {
                    "title": task.title, "cap": t(f"cap.{cap}"), "used": _format(cap, used),
                    "limit": _format(cap, limit), "next": _format(cap, limit * CAP_CONTINUE_FACTOR)}}]
                parts.extend(plan_lines(self.plans.get(task_id)))
                oid = self.notifier.enqueue(task_id, OutgoingKind.TEXT, {"parts": parts}, purpose="notice")
        if oid is not None:
            await self.notifier.announce(oid)

    def step_hook(self, lease, cfg) -> StepAdd | None:
        if not is_harness2(cfg.prompt_version):
            return None
        task_id = lease.task_id
        limits, usage = self.limits(task_id), self.usage(task_id)
        notes = []
        with transaction(self.conn):
            for cap in _CAPS:
                maximum, used = limits[cap], usage[cap]
                if used >= maximum * WRAP_UP_AT and self._event(task_id, cap, maximum, 80):
                    notes.append(builtin.NOTE_WRAP.format(
                        cap=t(f"cap.{cap}"), used=_format(cap, used), limit=_format(cap, maximum)))
            buckets = (math.floor(usage["tool_calls"] / limits["tool_calls"] / REMAINING_HINT_STEP + 1e-10),)
            previous = self._buckets.get(task_id)
            before = previous[1:] if previous and previous[0] == lease.generation else (0,)
            if any(current > old for current, old in zip(buckets, before)):
                notes.append(builtin.NOTE_REMAINING.format(
                    calls=max(0, int(limits["tool_calls"] - usage["tool_calls"])),
                    minutes=max(0, math.ceil(limits["minutes"] - usage["minutes"]))))
            for note in notes:
                self.history.append(cfg.session_id, EntryKind.SYSTEM_NOTE, {"text": note}, role="system")
        self._buckets[task_id] = (lease.generation, *buckets)
        return StepAdd(notes=notes) if notes else None

    def on_continue(self, task_id: str, cap: float | None = None) -> None:
        if cap is not None and (not math.isfinite(cap) or cap <= 0):
            raise ValueError("task cap must be a finite positive number")
        with transaction(self.conn):
            limits = self.limits(task_id)
            hit = self.conn.execute("SELECT cap,limit_value FROM cap_events WHERE task_id=? AND level=100",
                                    (task_id,)).fetchall()
            changes = {kind: cap if cap is not None else value * CAP_CONTINUE_FACTOR
                       for kind, value in hit if limits[kind] == value}
            if changes:
                self.tasks.set_caps(task_id, {**limits, **changes})
