"""提问工具和问题卡（第 7.8 节）：任务停在没回答的问题卡上、让出名额；用户回答（按钮或打字）后接着做。"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Callable

from agentscope.message import ToolResultState

from megent.cards import FREE_TEXT, Card, CardOption, CardService
from megent.db import transaction
from megent.harness.plan import PlanStore
from megent.harness.turns import StepAdd, is_harness2
from megent.history.store import EntryKind, HistoryStore
from megent.logs import log_event
from megent.memory.recall import Scope, scope_for
from megent.personas import DEFAULT_PERSONA
from megent.memory.relate import near_same
from megent.tasks.store import Lease, TaskConfig, TaskState as S, TaskStore
from megent.tools.service_tools import ToolOutcome

log = logging.getLogger("megent.harness.ask")
_MEM_LINE_RE = re.compile(r"^\[记忆 ([^\s·\]]+)[^\]]*\]\s*(.+?)(?:〔来源：.*)?$")

QUESTION_CARD = "task_question"
ALREADY_OPEN = "已经有一张问题卡在等用户回答，先等它。"
SENT = "问题卡已发出。不依赖这个答案的工作可以接着做；没有了就结束这一轮。"


class AskService:
    def __init__(self, conn: sqlite3.Connection, tasks: TaskStore, history: HistoryStore,
                 cards: CardService, plans: PlanStore, wake: Callable[[], None]) -> None:
        self.conn = conn
        self.tasks = tasks
        self.history = history
        self.cards = cards
        self.plans = plans
        self.wake = wake
        self.letgo = None
        self.evidence = None
        self.recall = None
        self.on_takeover = None
        cards.on_answer(QUESTION_CARD, self._on_answer, self._after_answer)

    # ---- 读 ----
    def open_card(self, task_id: str) -> Card | None:
        r = self.conn.execute("SELECT id FROM cards WHERE task_id=? AND kind=? AND status='open'"
                              " ORDER BY created_at, rowid LIMIT 1", (task_id, QUESTION_CARD)).fetchone()
        return self.cards.get(r[0]) if r else None

    def _undelivered(self, task_id: str) -> list[Card]:
        out = []
        for r in self.conn.execute("SELECT id FROM cards WHERE task_id=? AND kind=? AND status='answered'"
                                   " ORDER BY answered_at, rowid", (task_id, QUESTION_CARD)).fetchall():
            c = self.cards.get(r[0])
            if not c.data.get("delivered"):
                out.append(c)
        return out

    # ---- 工具 ----
    async def tool(self, lease: Lease, cfg: TaskConfig, args: dict, record_id: int | None) -> ToolOutcome:
        task_id = lease.task_id
        if self.letgo is not None and await self.letgo.is_let_go(task_id):
            from megent.prompts import builtin
            return ToolOutcome(builtin.NOTE_LETGO_ASK)
        if self.open_card(task_id) is not None:
            return ToolOutcome(ALREADY_OPEN, ToolResultState.ERROR)
        question = args["question"]
        opts = args.get("options") or []
        parts: list[dict] = [{"text_key": "question.card",
                              "params": {"title": self.tasks.get(task_id).title, "question": question}}]
        for o in opts:
            parts.append({"text": f"· {o['label']}：{o['consequence']}"})
        if args.get("recommendation"):
            parts.append({"text_key": "question.recommend", "params": {"text": args["recommendation"]}})
        step = args.get("blocking_step")
        plan = self.plans.get(task_id)
        if step and plan and 1 <= step <= len(plan.steps):
            parts.append({"text_key": "question.blocking",
                          "params": {"n": step, "step": plan.steps[step - 1]["text"]}})
        parts.append({"text_key": "question.free_text"})
        options = [CardOption(id=f"o{i}", label=o["label"]) for i, o in enumerate(opts, 1)]
        if args.get("takeover"):
            options.append(CardOption(id="takeover", label_key="computer.option.takeover"))
        data = {"question": question, "options": [o["label"] for o in opts],
                "free_text": True, "delivered": False, "stuck": False}

        def commit() -> list[int]:
            _, oid = self.cards.create_in_txn(task_id, QUESTION_CARD, {"parts": parts}, options, data=data)
            return [oid]
        return ToolOutcome(SENT, commit=commit)

    # ---- 回答 ----
    def _save_data(self, card: Card, **upd) -> Card:
        data = {**card.data, **upd}
        self.conn.execute("UPDATE cards SET data=? WHERE id=?", (json.dumps(data, ensure_ascii=False), card.id))
        return Card(**{**card.__dict__, "data": data})

    def _record(self, card: Card) -> tuple[Card, int]:
        """在事务里：记 USER_MESSAGE、置 delivered。"""
        task = self.tasks.get(card.task_id)
        eid = self.history.append(
            task.session_id, EntryKind.USER_MESSAGE,
            {"text": card.data["answer_text"], "files": [], "question": card.data.get("question", "")},
            role="user", channel=card.answered_via)
        return self._save_data(card, delivered=True, entry_id=eid), eid

    def _on_answer(self, card: Card, option_id: str) -> list[int]:
        if card.task_id is None:
            return []
        text = card.answer or "" if option_id == FREE_TEXT else next(
            o.text() for o in card.options if o.id == option_id)
        card = self._save_data(card, answer_text=text)
        if option_id == "takeover" and self.on_takeover is not None:
            return []
        task = self.tasks.get(card.task_id)
        if task.state is S.WAITING_ANSWER:
            self._record(card)
            self.tasks.transition(task.id, S.QUEUED, "answered")
            self.tasks.set_priority(task.id, 2)
        elif task.state is S.PAUSED and task.paused_from is S.WAITING_ANSWER:
            self._record(card)
            self.conn.execute("UPDATE tasks SET paused_from=? WHERE id=?", (S.QUEUED.value, task.id))
        if card.data.get("stuck") and option_id == "pause":
            self.tasks.pause(task.id, "user", "user")
        # RUNNING 等：先不记，等下一轮推理前由 step_hook 记
        return []

    async def _after_answer(self, card: Card, option_id: str) -> None:
        if option_id == "takeover" and self.on_takeover is not None and card.task_id is not None:
            await self.on_takeover(card.task_id)
            return
        self._check_needless_question(card, option_id)
        self.wake()

    def _check_needless_question(self, card: Card, option_id: str) -> None:
        if self.evidence is None or self.recall is None or card.task_id is None:
            return
        try:
            task = self.tasks.get(card.task_id)
            if task.persona_id != DEFAULT_PERSONA:
                return
            question = str(card.data.get("question", "")).strip()
            answer = (
                card.answer or ""
                if option_id == FREE_TEXT
                else next((o.text() for o in card.options if o.id == option_id), "")
            ).strip()
            if not question or not answer:
                return
            out = self.recall.search_memory(
                scope_for(self.conn, None, str(task.drawer), task.project, task.persona_id), [question]
            )
            first = next((ln for ln in out.splitlines() if ln.strip()), "")
            m = _MEM_LINE_RE.match(first)
            if not m:
                return
            rec_id = m.group(1)
            mem = getattr(self.recall, "_memory", None)
            rec = mem.get(rec_id) if mem is not None else None
            content = rec.content if rec is not None else m.group(2)
            if near_same(content, answer):
                self.evidence.add(
                    str(task.drawer),
                    "needless_question",
                    f"question:{card.id}",
                    {"question": question, "answer": answer, "record_id": rec_id},
                )
        except Exception as exc:
            log_event(log, "evidence.hook_failed", hook="needless_question", error_type=type(exc).__name__)

    # ---- 钩子 ----
    def _deliver(self, task_id: str) -> list[dict]:
        inputs = []
        for c in self._undelivered(task_id):
            with transaction(self.conn):
                c, eid = self._record(c)
            inputs.append({"entry_id": eid, "text": c.data["answer_text"], "files": []})
        return inputs

    def step_hook(self, lease: Lease, cfg: TaskConfig) -> StepAdd | None:
        inputs = self._deliver(lease.task_id)
        return StepAdd(inputs=inputs, notes=[]) if inputs else None

    def end_hook(self, lease: Lease, cfg: TaskConfig, final_text: str) -> dict | None:
        if not is_harness2(cfg.prompt_version):
            return None
        inputs = self._deliver(lease.task_id)
        if inputs:
            return {"action": "again", "inputs": inputs, "notes": []}
        if self.open_card(lease.task_id) is not None:
            self.tasks.park(lease.task_id, S.WAITING_ANSWER, "parked_question")
            return {"action": "exit"}
        return None
