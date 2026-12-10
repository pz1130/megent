"""计划清单（第 7.7 节"先列计划"）：agent 用 Plan 工具写下、更新；控制服务据此汇报进度、说"在干嘛"。"""
from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass

from megent.db import now_iso, transaction
from megent.logs import log_event
from megent.tasks.store import Lease, TaskConfig
from megent.tools.service_tools import ToolOutcome

log = logging.getLogger("megent.plan")


def _clean(steps: list[dict]) -> list[dict]:
    return [{"text": str(s["text"]), "done": bool(s["done"])} for s in steps]


@dataclass(frozen=True)
class Plan:
    version: int
    steps: list[dict]                     # [{"text": str, "done": bool}]

    @property
    def total(self) -> int:
        return len(self.steps)

    @property
    def done(self) -> int:
        return sum(1 for s in self.steps if s["done"])

    @property
    def percent(self) -> int:
        return self.done * 100 // self.total if self.total else 0

    def current(self) -> tuple[int, str] | None:
        """第一个没勾的步骤（编号从 1 起）；都勾了就是 None。"""
        for i, s in enumerate(self.steps, 1):
            if not s["done"]:
                return i, s["text"]
        return None


class PlanStore:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def get(self, task_id: str) -> Plan | None:
        r = self.conn.execute("SELECT version, steps FROM task_plans WHERE task_id=?", (task_id,)).fetchone()
        return Plan(r[0], json.loads(r[1])) if r else None

    def save(self, task_id: str, steps: list[dict]) -> Plan:
        """存一份完整的新清单，版本加一。调用方开了事务就并进去。"""
        clean = _clean(steps)
        with transaction(self.conn):
            r = self.conn.execute("SELECT version FROM task_plans WHERE task_id=?", (task_id,)).fetchone()
            version = (r[0] if r else 0) + 1
            self.conn.execute(
                "INSERT INTO task_plans (task_id, version, steps, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(task_id) DO UPDATE SET version=excluded.version, steps=excluded.steps, "
                "updated_at=excluded.updated_at",
                (task_id, version, json.dumps(clean, ensure_ascii=False), now_iso()))
        return Plan(version, clean)

    def current_step(self, task_id: str) -> str | None:
        """给 Resumer 的恢复说明和"在干嘛"用（给模型看的，不进翻译文件）。"""
        plan = self.get(task_id)
        cur = plan.current() if plan else None
        return f"第 {cur[0]} 步：{cur[1]}" if cur else None


class PlanTool:
    """Plan 工具的处理器：ServiceTools.register("Plan", PlanTool(plans, progress))。"""

    def __init__(self, plans: PlanStore, progress) -> None:
        self._plans = plans
        self._progress = progress            # ProgressReporter

    async def __call__(self, lease: Lease, cfg: TaskConfig, args: dict, record_id: int | None) -> ToolOutcome:
        """不在这里存：存计划放进 commit，和工具结果同一个事务。被停、被取消的调用什么都不留。"""
        task_id = lease.task_id
        steps = _clean(args["steps"])
        cur = self._plans.get(task_id)
        expected = (cur.version if cur else 0) + 1
        plan = Plan(expected, steps)

        def commit() -> list[int]:
            saved = self._plans.save(task_id, steps)          # 并进网关的事务
            if saved.version != expected:                      # 中间有别的 Plan 调用先存了：只记日志（不抄步骤文字）
                log_event(log, "plan.version_drift", task_id=task_id, expected=expected, saved=saved.version)
            return []

        async def after() -> None:
            await self._progress.after_plan(task_id)

        # 给模型看的工具结果，不进翻译文件
        return ToolOutcome(f"计划已记下（第 {plan.version} 版，共 {plan.total} 步，已完成 {plan.done} 步）",
                           commit=commit, after=after)
