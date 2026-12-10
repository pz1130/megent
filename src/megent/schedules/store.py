"""Persistent schedule proposals, confirmation cards and revision-safe edits."""
from __future__ import annotations

import json
import secrets
import sqlite3
import time
from collections.abc import Callable
from datetime import datetime

from megent.cards import Card, CardOption, CardService
from megent.db import now_iso, transaction
from megent.drawers import Drawer, TASK_DRAWERS, resolve_task_drawer
from megent.harness import limits
from megent.harness.budget import Budget
from megent.i18n import t
from megent.outbox import Notifier, OutgoingKind
from megent.schedules import rules


_CONFIRM = "schedule_confirm"
_LIVE = ("active", "paused")
_CONTENT = ("text", "task_text", "kind", "rule", "est_run", "est_month", "est_currency", "est_estimated")


class ScheduleProposalExpired(ValueError):
    """The date passed while interpreting the request."""


class ScheduleEditStale(ValueError):
    """The proposed edit no longer refers to a live revision."""


def _rows(cursor: sqlite3.Cursor) -> list[dict]:
    fields = [col[0] for col in cursor.description]
    rows = [dict(zip(fields, row)) for row in cursor.fetchall()]
    for row in rows:
        row["rule"] = json.loads(row["rule"])
    return rows


class ScheduleStore:
    def __init__(self, conn: sqlite3.Connection, settings, cards: CardService, notifier: Notifier,
                 budget: Budget, tasks, clock: Callable[[], float] = time.time) -> None:
        self.conn = conn
        self.settings = settings
        self.cards = cards
        self.notifier = notifier
        self.budget = budget
        self.tasks = tasks
        self.clock = clock
        cards.on_answer(_CONFIRM, self._answer, self._after_answer)

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.clock(), rules.local_tz())

    def get(self, schedule_id: str) -> dict | None:
        rows = _rows(self.conn.execute("SELECT * FROM schedules WHERE id=?", (schedule_id,)))
        return rows[0] if rows else None

    def list_active(self) -> list[dict]:
        return _rows(self.conn.execute(
            "SELECT * FROM schedules WHERE status IN ('active', 'paused') ORDER BY created_at, rowid"))

    def _estimate(self, schedule_id: str | None, kind: str, rule: dict, now: datetime) -> tuple[float, float, str, bool]:
        currency = self.budget.currency()
        if kind == "reminder":
            return 0.0, 0.0, currency, False
        costs = [self.budget.task_cost(tid) for (tid,) in self.conn.execute(
            "SELECT sr.task_id FROM schedule_runs sr JOIN tasks t ON sr.task_id=t.id "
            "WHERE sr.schedule_id=? AND sr.status='started' AND t.state IN ('done','failed','cancelled') "
            "ORDER BY sr.due_at DESC LIMIT ?", (schedule_id, limits.SCHEDULE_ESTIMATE_RUNS))]
        if not costs:
            costs = [self.budget.task_cost(tid) for (tid,) in self.conn.execute(
                "SELECT id FROM tasks WHERE prompt_version NOT IN ('stage0-1','stage1-1') "
                "AND state IN ('done','failed','cancelled') ORDER BY updated_at DESC, rowid DESC LIMIT ?",
                (limits.SCHEDULE_ESTIMATE_TASKS,))]
        per_run = sum(costs) / len(costs) if costs else limits.DEFAULT_RUN_ESTIMATE
        return per_run, per_run * rules.runs_in(rule, now, limits.SCHEDULE_ESTIMATE_DAYS), currency, not costs

    async def propose(self, text: str, entry_id: int, parsed: dict, replaces: str | None = None,
                      drawer: str | None = None, *, base_rev: int | None = None) -> str:
        sid, oid = self.propose_in_txn(text, entry_id, parsed, replaces, drawer, base_rev=base_rev)
        await self.notifier.announce(oid)
        await self.cards.push("home.changed", {})
        return sid

    def propose_in_txn(self, text: str, entry_id: int, parsed: dict, replaces: str | None = None,
                       drawer: str | None = None, *, base_rev: int | None = None) -> tuple[str, int]:
        """Create the proposal and card in the same transaction as a caller's inbound receipt."""
        with transaction(self.conn):
            old = self.get(replaces) if replaces else None
            if replaces and (old is None or old["status"] not in _LIVE):
                raise ScheduleEditStale(replaces)
            if old is not None:
                drawer = old["drawer"]
                if base_rev is not None and base_rev != old["rev"]:
                    raise ScheduleEditStale(replaces)
                base_rev = old["rev"]
            if drawer is None:
                hint = parsed.get("drawer_hint")
                parsed_hint = Drawer.parse(hint) if isinstance(hint, str) and hint in ("work", "bank", "personal") else None
                drawer = resolve_task_drawer(text, parsed_hint).drawer
            if isinstance(drawer, str):
                drawer = Drawer.parse(drawer)
            if drawer not in TASK_DRAWERS:
                raise ValueError("invalid schedule drawer")

            kind, rule = parsed["kind"], parsed["rule"]
            now = self.now()
            if kind not in ("task", "reminder") or not parsed["task_text"].strip():
                raise ValueError("invalid schedule content")
            if not rules.future_rule(rule, now):
                raise ScheduleProposalExpired(entry_id)
            redactor = self.notifier.redactor
            text, task_text = redactor.redact_obj((text, parsed["task_text"].strip()))
            per_run, per_month, currency, estimated = self._estimate(replaces, kind, rule, now)
            sid, at = "sc_" + secrets.token_hex(4), now_iso()
            body = self._card_prompt(kind, drawer, task_text, rule, per_run, per_month, currency, estimated)
            cid, oid = self.cards.create_in_txn(
                None, _CONFIRM, body,
                [CardOption(choice, label_key=f"schedule.option.{choice}") for choice in ("confirm", "cancel")],
                data={"schedule_id": sid})
            fields = ("id", "drawer", *_CONTENT, "status", "created_entry_id", "card_id", "replaces",
                      "base_rev", "created_at", "updated_at")
            values = (sid, drawer, text, task_text, kind, json.dumps(rule), per_run, per_month,
                      currency, estimated, "pending", entry_id, cid, replaces, base_rev, at, at)
            placeholders = ", ".join("?" for _ in fields)
            self.conn.execute(f"INSERT INTO schedules ({', '.join(fields)}) VALUES ({placeholders})", values)
        return sid, oid

    def _card_prompt(self, kind: str, drawer: str, text: str, rule: dict, per_run: float,
                     per_month: float, currency: str, estimated: bool) -> dict:
        params = {"what": text, "when": rules.describe(rule)}
        if kind == "reminder":
            return {"text_key": "schedule.card_reminder", "params": params}
        return {"text_key": "schedule.card", "params": {
            **params, "drawer": t(f"drawer.{drawer}"),
            "run": self.budget._money(per_run, currency), "month": self.budget._money(per_month, currency),
            "estimated": t("budget.estimated") if estimated else ""}}

    def _notice(self, key: str, sid: str, **params) -> list[int]:
        body = {"text_key": key, "params": params, "schedule_sources": [sid]}
        return [self.notifier.enqueue(None, OutgoingKind.TEXT, body, purpose="notice")]

    def _status(self, schedule_id: str, status: str, due: datetime | None = None) -> None:
        self.conn.execute("UPDATE schedules SET status=?, next_due_at=?, updated_at=? WHERE id=?",
                          (status, due.timestamp() if due is not None else None, now_iso(), schedule_id))

    def _supersede(self, schedule_id: str) -> list[str]:
        cards = [cid for (cid,) in self.conn.execute(
            "UPDATE schedules SET status='superseded', updated_at=? WHERE replaces=? AND status='pending' "
            "RETURNING card_id", (now_iso(), schedule_id)) if cid]
        return self.cards.void_ids_in_txn(cards)

    def _answer(self, card: Card, option: str) -> list[int]:
        row = self.get(card.data["schedule_id"])
        if row is None:
            return []
        sid, what, rule = row["id"], row["task_text"], row["rule"]
        if row["status"] != "pending":
            return self._notice("schedule.edit_stale", sid, what=what)
        if option == "cancel":
            self._status(sid, "declined")
            return []
        old = self.get(row["replaces"]) if row["replaces"] else None
        if row["replaces"] and (old is None or old["status"] not in _LIVE or old["rev"] != row["base_rev"]):
            self._status(sid, "superseded")
            return self._notice("schedule.edit_stale", sid, what=what)
        due, when = rules.next_due(rule, self.now()), rules.describe(rule)
        if due is None:
            self._status(sid, "expired")
            return self._notice("schedule.expired", sid, what=what, when=when)
        if old is None:
            self._status(sid, "active", due)
            return self._notice("schedule.created", sid, what=what, when=when)

        fields = ", ".join(f"{field}=?" for field in _CONTENT)
        content = [json.dumps(rule) if key == "rule" else row[key] for key in _CONTENT]
        self.conn.execute(f"UPDATE schedules SET {fields}, next_due_at=?, rev=rev+1, updated_at=? WHERE id=?",
                          (*content, due.timestamp(), now_iso(), old["id"]))
        self._status(sid, "merged")
        voided = self._supersede(old["id"])
        if voided:
            self.conn.execute("UPDATE cards SET data=json_set(data, '$.voided_edits', json(?)) WHERE id=?",
                              (json.dumps(voided), card.id))
        paused = t("schedule.edited_paused") if old["status"] == "paused" else ""
        return self._notice("schedule.edited", sid, what=what, when=when, paused=paused)

    async def _after_answer(self, card: Card, option: str) -> None:
        await self.cards.announce_void(card.data.get("voided_edits", []))

    def pause(self, schedule_id: str) -> None:
        self.conn.execute("UPDATE schedules SET status='paused', updated_at=? WHERE id=? AND status='active'",
                          (now_iso(), schedule_id))

    def resume(self, schedule_id: str) -> str:
        with transaction(self.conn):
            row = self.get(schedule_id)
            if row is None:
                raise KeyError(schedule_id)
            if row["status"] != "paused":
                return row["status"]
            due = rules.next_due(row["rule"], self.now())
            status = "active" if due is not None else "expired"
            self._status(schedule_id, status, due)
        return status

    def delete_in_txn(self, schedule_id: str) -> list[str]:
        with transaction(self.conn):
            self._status(schedule_id, "deleted")
            return self._supersede(schedule_id)

    async def delete(self, schedule_id: str) -> None:
        await self.cards.announce_void(self.delete_in_txn(schedule_id))


def drop_for_entries(conn: sqlite3.Connection, entry_ids: list[int]) -> list[int]:
    """Drop schedule instructions and return IDs of the scrubbed task-history copies."""
    from megent.harness.summary import drop_summaries_for_entries
    from megent.history.store import HistoryStore
    from megent.memory.forget import SCRUBBED, scrub_outgoing_message
    from megent.secrets.redact import Redactor
    from megent.tasks.store import TaskState, TaskStore, TERMINAL

    with transaction(conn):
        sources = conn.execute(
            "SELECT id, replaces, base_rev, status FROM schedules "
            "WHERE created_entry_id IN (SELECT value FROM json_each(?))", (json.dumps(entry_ids),)).fetchall()
        affected: dict[str, int] = {}
        discarded = {sid for sid, _, _, _ in sources}
        for sid, replaces, base_rev, status in sources:
            if replaces is None:
                affected[sid] = 0
            elif status == "merged":
                revision = base_rev + 1
                affected[replaces] = min(revision, affected.get(replaces, revision))

        history = HistoryStore(conn, Redactor())
        tasks = TaskStore(conn)
        copied_entries = []
        for sid, revision in affected.items():
            discarded.update(r[0] for r in conn.execute("SELECT id FROM schedules WHERE replaces=?", (sid,)))
            discarded.add(sid)
            copies = conn.execute(
                "SELECT e.id, t.id, t.state FROM entries e JOIN tasks t ON e.session_id=t.session_id "
                "WHERE t.schedule_id=? AND e.deleted=0 AND json_extract(e.content,'$.schedule_revision')>=?",
                (sid, revision)).fetchall()
            for tid, state in {(tid, state) for _, tid, state in copies}:
                if TaskState(state) not in TERMINAL:
                    tasks.transition(tid, TaskState.CANCELLED, "schedule_source_forgotten")
                    tasks.invalidate(tid)
                conn.execute("UPDATE tasks SET title='' WHERE id=?", (tid,))
            for eid, _, _ in copies:
                history.delete(eid)
                copied_entries.append(eid)
        if copied_entries:
            drop_summaries_for_entries(conn, copied_entries)
        if not discarded:
            return copied_entries
        ids = json.dumps(sorted(discarded))
        conn.execute(
            "UPDATE cards SET prompt=?, status=CASE WHEN status='open' THEN 'void' ELSE status END "
            "WHERE id IN (SELECT card_id FROM schedules WHERE id IN (SELECT value FROM json_each(?)))",
            (json.dumps(SCRUBBED, ensure_ascii=False), ids))
        conn.execute("UPDATE schedules SET text='', task_text='', status='deleted', next_due_at=NULL, updated_at=? "
                     "WHERE id IN (SELECT value FROM json_each(?))", (now_iso(), ids))
        for (oid,) in conn.execute(
                "SELECT id FROM outgoing WHERE kind='text' "
                "AND (schedule_id IN (SELECT value FROM json_each(?)) "
                "OR EXISTS (SELECT 1 FROM json_each(body,'$.schedule_sources') src "
                "JOIN json_each(?) dropped ON src.value=dropped.value))", (ids, ids)).fetchall():
            scrub_outgoing_message(conn, oid)
            conn.execute("UPDATE outgoing SET push_after=NULL WHERE id=?", (oid,))
    return copied_entries
