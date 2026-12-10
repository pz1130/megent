"""Choose a conversation before any user text is delivered to its agent."""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Literal

from megent.cards import CardOption
from megent.harness.ask import QUESTION_CARD
from megent.harness.limits import ROUTE_MAX_CANDIDATES
from megent.outbox import render_text
from megent.models.background import BadModelOutput
from megent.models.gateway import ModelUnavailable
from megent.prompts.templates import load


@dataclass(frozen=True)
class RouteDecision:
    kind: Literal["new", "task", "answer", "ask_task", "ask_card"]
    route: str
    task_id: str | None = None
    card_id: str | None = None
    candidates: tuple[str, ...] = ()


ROUTE_SCHEMA = {"type": "object", "required": ["target", "clear"], "additionalProperties": False,
                "properties": {"target": {"type": "string"}, "clear": {"type": "boolean"}}}


class TaskRouter:
    def __init__(self, conn, tasks, history, cards, bg, notifier):
        self.conn, self.tasks, self.history = conn, tasks, history
        self.cards, self.bg, self.notifier = cards, bg, notifier

    def task_of_reply(self, channel, reply_to):
        if not reply_to:
            return None, None
        if channel == "feishu":
            card = self.conn.execute(
                "SELECT c.task_id,c.id FROM card_renderings r JOIN cards c ON c.id=r.card_id "
                "WHERE r.channel=? AND r.external_message_id=?", (channel, reply_to)).fetchone()
            if card:
                return tuple(card)
            row = self.conn.execute(
                "SELECT g.task_id,g.body FROM outbox b JOIN outgoing g ON g.id=b.outgoing_id "
                "WHERE b.channel=? AND b.external_id=? ORDER BY b.id DESC LIMIT 1", (channel, reply_to)).fetchone()
        elif channel == "client":
            row = self.conn.execute("SELECT task_id,body FROM outgoing WHERE id=?", (reply_to,)).fetchone()
        else:
            row = None
        return (row[0], json.loads(row[1]).get("card_id")) if row else (None, None)

    def candidates(self, exclude=None):
        return self.conn.execute(
            "SELECT id,title,drawer,session_id FROM tasks WHERE state NOT IN ('done','failed','cancelled') "
            "AND id IS NOT ? ORDER BY created_at DESC,rowid DESC LIMIT ?", (exclude, ROUTE_MAX_CANDIDATES)).fetchall()

    def target(self, task_id, route):
        q = self.conn.execute("SELECT id FROM cards WHERE task_id=? AND kind=? AND status='open' "
                              "ORDER BY created_at,rowid LIMIT 1", (task_id, QUESTION_CARD)).fetchone()
        return RouteDecision("answer", route, task_id, q[0]) if q else RouteDecision("task", route, task_id)

    async def decide(self, text, channel, reply_to, page_task, force_new=False, *, external_id=None,
                     allow_habit_edit=True):
        if force_new:
            return RouteDecision("new", "button")
        task_id, card_id = self.task_of_reply(channel, reply_to)
        if task_id:
            return self.target(task_id, "reply_to")
        if card_id and allow_habit_edit and self.cards.is_open(card_id):
            card = self.cards.get(card_id)
            if card.data.get("free_text") or card.kind == "habit_edit":
                return RouteDecision("answer", "reply_to", card_id=card_id)
        if page_task and self.conn.execute("SELECT 1 FROM tasks WHERE id=?", (page_task,)).fetchone():
            return self.target(page_task, "page")
        from megent.habits.cards import FREE_TEXT_CARD_KINDS
        kinds = tuple(sorted(FREE_TEXT_CARD_KINDS)) if allow_habit_edit else (QUESTION_CARD,)
        placeholders = ",".join("?" for _ in kinds)
        questions = self.conn.execute(f"SELECT id,task_id FROM cards WHERE kind IN ({placeholders}) AND status='open' "
                                      "ORDER BY created_at,rowid", kinds).fetchall()
        if len(questions) == 1:
            card, task = questions[0]
            return RouteDecision("answer", "answer", task, card)
        if questions:
            return RouteDecision("ask_card", "asked", candidates=tuple(q[0] for q in questions))

        rows = self.candidates()
        ids = tuple(row[0] for row in rows)
        if not ids:
            return RouteDecision("new", "new")
        uncertain = RouteDecision("ask_task", "asked", candidates=ids)
        if len({row[2] for row in rows}) > 1:
            return uncertain
        lines = []
        for tid, title, _, sid in rows:
            latest = self.conn.execute(
                "SELECT json_extract(content,'$.text') FROM entries WHERE session_id=? AND deleted=0 "
                "AND kind IN ('user_message','model_text') ORDER BY id DESC LIMIT 1", (sid,)).fetchone()
            lines.append(f"{tid}｜{title}｜最近一句：{(latest[0] or '')[:100] if latest else ''}")
        template = load("route")
        system, user = template.render(tasks="\n".join(lines), text=self.history.redactor.redact(text).text)
        try:
            result, _ = await self.bg.complete_json(f"route:{channel}:{external_id or uuid.uuid4().hex}",
                                                     template.version, system, user, ROUTE_SCHEMA)
        except (ModelUnavailable, BadModelOutput):
            return uncertain
        if result["clear"] and result["target"] in ids:
            return RouteDecision("task", "single", result["target"], candidates=ids)
        if result["clear"] and result["target"] == "new":
            return RouteDecision("new", "new", candidates=ids)
        return uncertain

    def ask_in_txn(self, decision, held):
        questions = decision.kind == "ask_card"
        options = []
        for candidate in decision.candidates:
            card = self.cards.get(candidate) if questions else None
            tid = card.task_id if card else candidate
            label = self.tasks.get(tid).title if tid else render_text(card.prompt)
            options.append(CardOption(candidate, label=label))
        if not questions and "command" not in held:
            options.append(CardOption("new", label_key="task.option_new"))
        return self.cards.create_in_txn(None, "route_which",
            {"text_key": "route.which_card" if questions else "task.which"}, options,
            data={"held": held, "candidates": list(decision.candidates), "questions": questions})

    async def ask(self, decision, held):
        cid, oid = self.ask_in_txn(decision, held)
        await self.notifier.announce(oid)
        await self.cards.push("home.changed", {})
        return cid
