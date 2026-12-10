"""状态汇总与等待说明（第 3.1、3.3、7.7、7.13 节）。"""
from __future__ import annotations

import json
import sqlite3

from megent.harness.ask import QUESTION_CARD
from megent.harness.plan import PlanStore
from megent.i18n import t
from megent.outbox import render_text
from megent.tasks.store import Task, TaskState, TaskStore

WAITING_TEXT_CHARS = 40

_STATE_ORDER = {
    TaskState.RUNNING: 0,
    TaskState.VERIFYING: 1,
    TaskState.QUEUED: 2,
    TaskState.WAITING_ANSWER: 3,
    TaskState.WAITING_APPROVAL: 3,
    TaskState.PAUSED: 4,
}

_SHORT_PAUSE_REASONS = {
    "budget_exhausted": "pause.short.budget_exhausted",
    "model_failing": "pause.short.model_failing",
    "config_missing": "pause.short.config_missing",
}


def _clip(text: str, limit: int = WAITING_TEXT_CHARS) -> str:
    return " ".join(line.strip() for line in text.splitlines() if line.strip())[:limit]


def _short_pause_reason(reason: str | None) -> str:
    if not reason:
        return t("task.status.paused")
    if reason == "cap" or reason.startswith("cap_"):
        return t("pause.short.cap")
    if key := _SHORT_PAUSE_REASONS.get(reason):
        return t(key)
    return reason


def _question_text(prompt: dict, data: dict) -> str:
    parts = prompt.get("parts")
    if isinstance(parts, list) and parts and isinstance(parts[0], dict):
        first = parts[0]
        if first.get("text_key") == "question.card":
            q = (first.get("params") or {}).get("question")
            if isinstance(q, str) and q.strip():
                return q
        if first.get("text_key") == "question.stuck":
            return render_text(first)
    question = data.get("question")
    if isinstance(question, str) and question.strip():
        return question
    return render_text(prompt)


def _waiting_body(conn: sqlite3.Connection, task: Task) -> dict | None:
    row = conn.execute(
        "SELECT kind, prompt, data FROM cards WHERE task_id=? AND status='open' "
        "ORDER BY CASE WHEN kind=? THEN 0 ELSE 1 END, created_at, rowid LIMIT 1",
        (task.id, QUESTION_CARD),
    ).fetchone()
    if row is not None:
        kind, prompt_json, data_json = row
        prompt = json.loads(prompt_json)
        if kind == QUESTION_CARD:
            data = json.loads(data_json) if data_json else {}
            return {"text_key": "home.waiting.answer", "params": {"text": _clip(_question_text(prompt, data))}}
        return {"text_key": "home.waiting.card", "params": {"text": _clip(render_text(prompt))}}
    if task.state is TaskState.PAUSED:
        if task.pause_by == "system":
            return {
                "text_key": "home.waiting.system",
                "params": {"reason": _short_pause_reason(task.pause_reason), "title": task.title},
            }
        return {"text_key": "home.waiting.paused", "params": {"title": task.title}}
    return None


def card_waiting_text(prompt: dict) -> str:
    """不属于具体任务的开着卡片：取提示前 40 字套 home.waiting.card。"""
    return t("home.waiting.card", text=_clip(render_text(prompt)))


def waiting_text(conn: sqlite3.Connection, task: Task) -> str | None:
    """首页"在等谁、要什么"和"在干嘛"的等待行；没有在等你或暂停时返回 None。"""
    body = _waiting_body(conn, task)
    return render_text(body) if body is not None else None


class StatusReport:
    def __init__(self, conn: sqlite3.Connection, tasks: TaskStore, plans: PlanStore) -> None:
        self.conn = conn
        self.tasks = tasks
        self.plans = plans

    def text(self) -> dict:
        active = sorted(self.tasks.active(), key=lambda task: _STATE_ORDER.get(task.state, 99))
        if not active:
            return {"text_key": "status.idle", "params": {}}
        parts: list[dict] = [{"text_key": "status.title"}]
        for task in active:
            plan = self.plans.get(task.id)
            if plan is None or plan.total == 0:
                done, total, step = 0, 0, t("status.no_plan")
            else:
                cur = plan.current()
                done, total = plan.done, plan.total
                step = cur[1] if cur is not None else t("status.all_done")
            parts.append({
                "text_key": "status.line",
                "params": {
                    "title": task.title,
                    "state": t(f"task.status.{task.state.value}"),
                    "done": done,
                    "total": total,
                    "step": step,
                },
            })
            if waiting := _waiting_body(self.conn, task):
                parts.append(waiting)
        return {"parts": parts}
