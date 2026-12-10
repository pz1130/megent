"""Detect repeated failed or unproductive tool calls and park the task on a question card."""
from __future__ import annotations

from megent.cards import CardOption
from megent.db import transaction
from megent.harness.ask import QUESTION_CARD
from megent.harness.calls import CallRecord
from megent.harness.limits import (STUCK_BAD_ARGS, STUCK_NO_PROGRESS_CALLS, STUCK_NO_PROGRESS_CALLS_FAST,
                                   STUCK_SAME_FAILURES)
from megent.harness.turns import is_harness2
from megent.i18n import t
from megent.tasks.store import TaskState


# 等待后台命令完成的轮询不算新的“原地打转”动作，避免一条慢 Bash + JobWait 被重复计数
_POLL_TOOLS = frozenset({"JobWait", "JobStatus"})


def detect(records: list[CallRecord], *, fast: bool = False) -> str | None:
    recent = records[:STUCK_SAME_FAILURES]
    if len(recent) == STUCK_SAME_FAILURES and all(call.outcome == "error" for call in recent):
        if len({(call.tool, call.args_hash) for call in recent}) == 1:
            return "same_failure"
    recent = records[:STUCK_BAD_ARGS]
    if len(recent) == STUCK_BAD_ARGS and all(call.outcome == "bad_args" for call in recent):
        return "bad_args"
    limit = STUCK_NO_PROGRESS_CALLS_FAST if fast else STUCK_NO_PROGRESS_CALLS
    actions = [call for call in records if call.tool not in _POLL_TOOLS]
    recent = actions[:limit]
    if len(recent) == limit and not any(call.produced for call in recent):
        if len({call.plan_done for call in recent}) == 1:
            return "no_progress"
    return None


class StuckWatch:
    def __init__(self, conn, tasks, calls, plans, cards, asklist):
        self.conn = conn
        self.tasks = tasks
        self.calls = calls
        self.plans = plans
        self.cards = cards
        self.asklist = asklist

    async def after_call(self, lease, cfg, record_id: int) -> bool:
        if not is_harness2(cfg.prompt_version):
            return False
        with transaction(self.conn):
            task = self.tasks.get(lease.task_id)
            if task.state is not TaskState.RUNNING or task.generation != lease.generation:
                return False
            cursor = self.conn.execute("SELECT stuck_after FROM tasks WHERE id=?", (task.id,)).fetchone()[0]
            if record_id <= cursor:
                return False
            fast = cfg.mode == "fast"
            limit = STUCK_NO_PROGRESS_CALLS_FAST if fast else STUCK_NO_PROGRESS_CALLS
            records = self.calls.progress_since(task.id, cursor, limit * 3)
            reason = detect(records, fast=fast)
            if reason is None:
                return False

            # Let an existing question be answered before raising the stuck question.
            if self.conn.execute(
                "SELECT 1 FROM cards WHERE task_id=? AND kind=? AND status='open'",
                (task.id, QUESTION_CARD),
            ).fetchone():
                return False

            plan = self.plans.get(task.id)
            step = plan.current() if plan else None
            n, label = step or (1, t("question.stuck.no_plan"))
            params = {"n": n, "step": label, "advice": t(f"question.stuck.advice.{reason}"),
                      "tries": t("question.stuck.separator").join(
                          f"{call.tool} ({t(f'question.stuck.outcome.{call.outcome}')})"
                          for call in records[:STUCK_SAME_FAILURES])}
            question = t("question.stuck", **params)
            options = [CardOption(id="continue", label_key="question.stuck.option_continue"),
                       CardOption(id="pause", label_key="question.stuck.option_pause")]
            _, oid = self.cards.create_in_txn(
                task.id, QUESTION_CARD, {"parts": [{"text_key": "question.stuck", "params": params},
                                                   {"text_key": "question.free_text"}]},
                options, data={"question": question, "free_text": True, "stuck": True, "delivered": False})
            self.conn.execute("UPDATE tasks SET stuck_after=? WHERE id=?", (records[0].id, task.id))
            self.tasks.park(task.id, TaskState.WAITING_ANSWER, "stuck")
            self.asklist.add(block="working", drawer=task.drawer, origin="stuck", seed=question)
        await self.cards.notifier.announce(oid)
        return True
