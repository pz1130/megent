"""Evaluate a task prompt before applying it and keep interrupted passes resumable."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone

from megent.aio import spawn
from megent.cards import Card
from megent.db import transaction
from megent.i18n import t
from megent.models.background import BadModelOutput
from megent.models.catalog import Slot
from megent.outbox import OutgoingKind
from megent.prompts.book import PromptBook

ESTIMATE_KIND = "exam_estimate_rollout"
BASELINE_PASSES = 2
CALLS_PER_ITEM = 3


class EvaluationChanged(RuntimeError):
    """The prompt, model slots, or exam items changed while the evaluation ran."""


def metric_lines(values: list[tuple[str, float, float]]) -> str:
    return "\n".join(f"{key}：{current:.2f} → {new:.2f}" for key, current, new in values)


class Rollouts:
    def __init__(self, conn, settings, runner, budget, cards, notifier, clock=time.time,
                 book: PromptBook | None = None):
        self.conn = conn
        self.settings = settings
        self.runner = runner
        self.budget = budget
        self.cards = cards
        self.notifier = notifier
        self.clock = clock
        self.book = book if book is not None else PromptBook(conn, settings)
        self.lock = asyncio.Lock()
        cards.on_answer(ESTIMATE_KIND, self._estimate_answer, self._after_estimate)

    def _now(self) -> str:
        return datetime.fromtimestamp(self.clock(), timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def finished(self, label: str) -> list[str]:
        current_items = getattr(self.runner, "finished_for_current_items", self.runner._finished)
        return current_items(label)

    def direct_reason(self, current: str, candidate: str, item_count: int) -> str | None:
        if self.book.used(candidate):
            return "rollback"
        if self.book.set_base(candidate) != self.book.set_base(current):
            return None                     # 换底子（比如 stage1 → stage2）一定要考试，不能顺带直接换
        if self.book.untested_only(current, candidate):
            return "untested"
        if self.book.is_user_set(candidate) and item_count == 0:
            return "no_exam_items"
        return None

    async def _apply_direct(self, current: str, candidate: str, reason: str) -> None:
        with transaction(self.conn):
            now = self._now()
            self.settings.set("prompts.task_version", candidate)
            self.settings.set("prompts.task_note", {"version": candidate, "note": reason})
            self.conn.execute(
                "INSERT INTO rollouts (kind, current, candidate, status, created_at, decided_at) "
                "VALUES ('prompt', ?, ?, 'applied', ?, ?)", (current, candidate, now, now))
        await self.cards.push("settings.changed", {})

    def supersede_stale(self) -> list[str]:
        with transaction(self.conn):
            cand = self.book.candidate()
            rows = self.conn.execute(
                "SELECT id, estimate_card_id FROM rollouts "
                "WHERE kind='prompt' AND status IN ('estimating','running','failed','waiting_you') AND candidate != ?",
                (cand,)).fetchall()
            if not rows:
                return []
            now = self._now()
            self.conn.executemany(
                "UPDATE rollouts SET status='superseded', decided_at=? WHERE id=?",
                [(now, rid) for rid, _ in rows])
            card_ids = [cid for _, cid in rows if cid]
            return self.cards.void_ids_in_txn(card_ids)

    def retest(self) -> bool:
        with transaction(self.conn):
            row = self.conn.execute(
                "SELECT id, status FROM rollouts WHERE kind='prompt' AND current=? AND candidate=? "
                "ORDER BY id DESC LIMIT 1", (self.book.current_set(), self.book.candidate())).fetchone()
            if row is None or row[1] not in ("kept", "failed"):
                return False
            self.conn.execute("UPDATE rollouts SET status='failed', decided_at=NULL WHERE id=?", (row[0],))
            return True

    def discard_pending(self) -> bool:
        """丢掉还没换上的改动。在用的是内置那套就存 None（继续跟着程序内置的升级走），不钉死名字。"""
        current = self.book.current_set()
        if self.book.latest_set() == current:
            return False
        self.settings.set("prompts.task_latest", current if self.book.is_user_set(current) else None)
        return True

    async def check_prompt(self) -> str | None:
        async with self.lock:
            self.book.refresh()
            current = self.settings.get("prompts.task_version")
            candidate = self.book.candidate()
            if candidate == current:
                return None
            item_count = self.runner.items_count()
            reason = self.direct_reason(current, candidate, item_count)
            if reason is not None:
                await self._apply_direct(current, candidate, reason)
                return "applied"
            if not item_count:
                return None
            row = self.conn.execute(
                "SELECT id, status, estimate_card_id FROM rollouts "
                "WHERE kind='prompt' AND current=? AND candidate=? ORDER BY id DESC LIMIT 1",
                (current, candidate)).fetchone()
            estimate_needed = row is None
            if row is None:
                rid = self.conn.execute(
                    "INSERT INTO rollouts (kind, current, candidate, status, created_at) "
                    "VALUES ('prompt', ?, ?, 'estimating', ?)", (current, candidate, self._now())).lastrowid
            else:
                rid, status, card_id = row
                if status not in ("running", "failed", "estimating"):
                    return None
                if status == "estimating" and card_id and self.cards.is_open(card_id):
                    return "estimating"
                estimate_needed = status in ("failed", "estimating")

            if estimate_needed:                       # 不再按每月预算先问"要花多少、跑不跑"：直接跑
                self.conn.execute("UPDATE rollouts SET status='running' WHERE id=?", (rid,))
            return await self._evaluate(rid, current, candidate)

    def _estimate_answer(self, card: Card, option: str) -> list[int]:
        status, decided_at = ("running", None) if option == "run" else ("kept", self._now())
        self.conn.execute(
            "UPDATE rollouts SET status=?, decided_at=? WHERE id=? AND estimate_card_id=? AND status='estimating'",
            (status, decided_at, card.data["rollout_id"], card.id))
        return []

    def _after_estimate(self, card: Card, option: str) -> None:
        if option == "run":
            spawn(self.resume_estimated(), what="rollout")

    async def resume_estimated(self) -> str | None:
        return await self.check_prompt()

    async def _evaluate(self, rid: int, current: str, candidate: str) -> str:
        old_label = self.runner.label(prompt_version=current)
        new_label = self.runner.label(prompt_version=candidate)
        active_items = getattr(self.runner, "active_item_ids", lambda: None)
        initial_items = active_items()
        slots = self.settings.get("models.slots")

        def verify_inputs() -> None:
            if (self.settings.get("prompts.task_version") != current
                    or self.book.candidate() != candidate
                    or self.settings.get("models.slots") != slots or active_items() != initial_items):
                raise EvaluationChanged("rollout inputs changed while evaluating")

        baseline = self.finished(old_label)
        while len(baseline) < BASELINE_PASSES:
            await self.runner.run(old_label, purpose="rollout_current", prompt_version=current, before_call=verify_inputs)
            verify_inputs()
            baseline = self.finished(old_label)
        baseline = baseline[-BASELINE_PASSES:]
        candidate_runs = self.finished(new_label)
        if not candidate_runs:
            await self.runner.run(new_label, purpose="rollout_candidate", prompt_version=candidate,
                                  before_call=verify_inputs)
            verify_inputs()
            candidate_runs = self.finished(new_label)
        candidate_run = candidate_runs[-1]
        worse = self.runner.compare(old_label, new_label)
        comparisons = await self.runner.comparisons(baseline[-1], candidate_run) if worse else []
        verify_inputs()
        # An empty overlap cannot distinguish a better prompt from an invalid evaluation.
        metrics = getattr(self.runner, "comparison_metrics", None)
        if metrics is not None and not metrics(old_label, new_label):
            raise BadModelOutput("rollout:no-comparable-exam-answers")
        with transaction(self.conn):
            row = self.conn.execute("SELECT status FROM rollouts WHERE id=?", (rid,)).fetchone()
            if row is None or row[0] != "running" or self.book.candidate() != candidate:
                raise EvaluationChanged("rollout superseded before commit")
            if worse:
                title = t("eval.what.prompt")
                parts = [{"text_key": "eval.worse", "params": {"what": title, "items": metric_lines(worse)}}]
                parts.extend({"text_key": "eval.comparison", "params": sample} for sample in comparisons)
                oid = self.notifier.enqueue(None, OutgoingKind.TEXT, {"parts": parts}, purpose="notice")
                status, decided_at = "waiting_you", None
            else:
                self.settings.set("prompts.task_version", candidate)
                self.settings.set("prompts.task_note", None)
                status, decided_at, oid = "applied", self._now(), None
            self.conn.execute(
                "UPDATE rollouts SET status=?, current_runs=?, candidate_run=?, worse=?, outgoing_id=?, decided_at=? "
                "WHERE id=?", (status, json.dumps(baseline), candidate_run, json.dumps(worse), oid, decided_at, rid))
        if oid is not None:
            await self.notifier.announce(oid)
        else:
            await self.cards.push("settings.changed", {})
        return status

    def _waiting_row(self, rollout_id: int | None = None):
        return self.conn.execute(
            "SELECT id, kind, current, candidate FROM rollouts "
            "WHERE kind IN ('prompt','background_model') AND status='waiting_you' AND (? IS NULL OR id=?) "
            "ORDER BY id DESC LIMIT 1", (rollout_id, rollout_id)
        ).fetchone()

    def waiting_id(self) -> int | None:
        row = self._waiting_row()
        return row[0] if row else None

    def waiting(self) -> bool:
        return self.waiting_id() is not None

    async def decide(self, upgrade: bool, *, rollout_id: int | None = None) -> bool:
        with transaction(self.conn):
            row = self._waiting_row(rollout_id)
            if row is None:
                return False
            rid, kind, current, candidate = row
            if kind == "prompt":
                if self.settings.get("prompts.task_version") != current:
                    self.conn.execute(
                        "UPDATE rollouts SET status='superseded', decided_at=? WHERE id=?", (self._now(), rid))
                    return False
                if upgrade:
                    self.settings.set("prompts.task_version", candidate)
                    self.settings.set("prompts.task_note", None)
                self.conn.execute(
                    "UPDATE rollouts SET status=?, decided_at=? WHERE id=?",
                    ("applied" if upgrade else "kept", self._now(), rid))
            else:
                from megent.eval.model_switch import apply_slot_decision
                apply_slot_decision(self.conn, self.settings, rid, Slot.BACKGROUND, candidate, upgrade)
            what = t(f"eval.what.{kind}")
            key = "eval.upgraded" if upgrade else "eval.not_upgraded"
            oid = self.notifier.enqueue(None, OutgoingKind.TEXT, {"text_key": key, "params": {"what": what}},
                                        purpose="notice")
        if upgrade or kind == "background_model":
            await self.cards.push("settings.changed", {})
        await self.notifier.announce(oid)
        return True

    def upgraded_line(self, task_id: str) -> dict | None:
        with transaction(self.conn):
            row = self.conn.execute(
                "SELECT id, candidate, worse FROM rollouts WHERE kind='prompt' AND status='applied' "
                "AND told_in_delivery=0 ORDER BY id LIMIT 1").fetchone()
            if row is None:
                return None
            rid, candidate, worse = row
            self.conn.execute("UPDATE rollouts SET told_in_delivery=1 WHERE id=?", (rid,))
        key = "deliver.prompt_manually_upgraded" if json.loads(worse) else "deliver.prompt_upgraded"
        return {"text_key": key, "params": {"version": candidate}}
