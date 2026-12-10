"""按计划步数汇报进度（第 7.7 节"按阶段汇报进度"）：长计划开工时发一条计划，做到 25 / 50 / 75% 各发一条。

progress_marks 记哪些点发过（mark = 0 是开工计划）；登记和入队在同一个事务里，提交以后才 announce。
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable

from megent.db import now_iso, transaction
from megent.harness.limits import MIN_STEPS_FOR_PROGRESS, PLAN_MESSAGE_ABOVE_STEPS, PROGRESS_MARKS
from megent.harness.plan import Plan, PlanStore
from megent.outbox import Notifier, OutgoingKind
from megent.tasks.store import TaskStore

PLAN_MARK = 0


def plan_lines(plan: Plan | None) -> list[dict]:
    if plan is None:
        return []
    # 步骤文字是模型写的，原样（入队时统一脱敏）
    return [{"text": "\n".join(("✓ " if s["done"] else "○ ") + s["text"] for s in plan.steps)}]


class ProgressReporter:
    def __init__(self, conn: sqlite3.Connection, tasks: TaskStore, plans: PlanStore, notifier: Notifier,
                 spend: Callable[[str], str] = lambda tid: "—",
                 extra_lines: list[Callable[[str], dict | None]] | None = None) -> None:
        self._conn = conn
        self._tasks = tasks
        self._plans = plans
        self._notifier = notifier
        self._spend = spend                  # Task 14 换成真实花费
        self._extra = list(extra_lines or [])

    def _sent_marks(self, task_id: str) -> set[int]:
        return {r[0] for r in self._conn.execute("SELECT mark FROM progress_marks WHERE task_id=?", (task_id,))}

    def _mark(self, task_id: str, mark: int, version: int, oid: int | None) -> None:
        self._conn.execute(
            "INSERT INTO progress_marks (task_id, mark, plan_version, outgoing_id, at) VALUES (?, ?, ?, ?, ?)",
            (task_id, mark, version, oid, now_iso()))

    def _last_report_steps(self, task_id: str) -> int | None:
        """上一次进度汇报发出时计划有几步（记在那条消息的 body.plan_steps 里）；还没发过就是 None。"""
        r = self._conn.execute(
            "SELECT g.body FROM progress_marks m JOIN outgoing g ON g.id = m.outgoing_id "
            "WHERE m.task_id=? AND m.mark > 0 ORDER BY m.outgoing_id DESC LIMIT 1", (task_id,)).fetchone()
        if r is None:
            return None
        n = json.loads(r[0]).get("plan_steps")
        return n if isinstance(n, int) else None

    def _report_body(self, task_id: str, plan: Plan, mark: int) -> dict:
        parts: list[dict] = [{"text_key": "progress.title",
                              "params": {"title": self._tasks.get(task_id).title, "mark": mark}},
                             *plan_lines(plan)]
        cur = plan.current()
        if cur is not None:
            parts.append({"text_key": "progress.next", "params": {"step": cur[1]}})
        parts.append({"text_key": "progress.spent",
                      "params": {"minutes": int(self._tasks.run_seconds(task_id) // 60),
                                 "cost": self._spend(task_id)}})
        for fn in self._extra:
            line = fn(task_id)
            if line is not None:
                parts.append(line)
        last = self._last_report_steps(task_id)
        if last is not None and last != plan.total:
            parts.append({"text_key": "progress.replanned", "params": {"n": plan.total}})
        return {"parts": parts, "plan_steps": plan.total}

    async def after_plan(self, task_id: str) -> list[int]:
        """Plan 工具记下计划之后调（提交以后，不在事务里）。返回发出的 outgoing 编号。"""
        oids: list[int] = []
        with transaction(self._conn):                # 中间没有 await：登记和入队一起提交
            plan = self._plans.get(task_id)
            if plan is None:
                return []
            sent = self._sent_marks(task_id)
            if plan.total > PLAN_MESSAGE_ABOVE_STEPS and PLAN_MARK not in sent:
                body = {"parts": [{"text_key": "plan.title", "params": {"n": plan.total}}, *plan_lines(plan)],
                        "plan_steps": plan.total}
                oid = self._notifier.enqueue(task_id, OutgoingKind.TEXT, body, purpose="plan")
                self._mark(task_id, PLAN_MARK, plan.version, oid)
                oids.append(oid)
            if plan.total >= MIN_STEPS_FOR_PROGRESS:
                crossed = [m for m in PROGRESS_MARKS if plan.percent >= m and m not in sent]
                if crossed and plan.current() is None:
                    # 全勾了：100% 就是交付，不再发进度；越过的点照样登记为发过
                    for m in crossed:
                        self._mark(task_id, m, plan.version, None)
                elif crossed:
                    top = max(crossed)
                    oid = self._notifier.enqueue(task_id, OutgoingKind.TEXT, self._report_body(task_id, plan, top),
                                                 purpose="progress")
                    for m in crossed:
                        self._mark(task_id, m, plan.version, oid)
                    oids.append(oid)
        for oid in oids:
            await self._notifier.announce(oid)
        return oids
