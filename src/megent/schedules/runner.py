"""Run confirmed schedules and persist each dispatch with its delivery or task."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import Callable
from datetime import datetime

from megent.control.intake import TITLE_CHARS
from megent.db import now_iso, transaction
from megent.drawers import Drawer
from megent.harness import limits
from megent.harness.turns import current_controls, current_mode, task_groups
from megent.history.store import EntryKind
from megent.i18n import fmt_datetime, t
from megent.logs import log_event
from megent.memory.recall import Layer2
from megent.outbox import OutgoingKind
from megent.schedules import rules
from megent.schedules.store import ScheduleStore
from megent.tasks.store import Origin, TaskState, TERMINAL, new_task_id


from megent.prompts import builtin
from megent.prompts.builtin import NOTE_SCHEDULE_RUN as RUN_NOTE
_EFFECT = tuple[str | None, int | None]
log = logging.getLogger(__name__)


class ScheduleRunner:
    def __init__(self, conn, settings, schedules: ScheduleStore, tasks, history, notifier, summaries, notes, lists,
                 wake: Callable[[], None], clock: Callable[[], float] = time.time) -> None:
        self.conn = conn
        self.settings = settings
        self.schedules = schedules
        self.tasks = tasks
        self.history = history
        self.notifier = notifier
        self.summaries = summaries
        self.notes = notes
        self.lists = lists
        self.wake = wake
        self.clock = clock

    def _active_run(self, sid: str) -> bool:
        row = self.conn.execute(
            "SELECT t.state FROM schedule_runs r JOIN tasks t ON t.id=r.task_id "
            "WHERE r.schedule_id=? AND r.status='started' ORDER BY r.id DESC LIMIT 1", (sid,)).fetchone()
        return row is not None and TaskState(row[0]) not in TERMINAL

    def _notice(self, key: str, *, schedule_id: str | None = None, hold: bool = True,
                source_ids: list[str] | None = None, **params) -> int:
        body = {"text_key": key, "params": params}
        if source_ids:
            body["schedule_sources"] = source_ids
        return self.notifier.enqueue(None, OutgoingKind.TEXT, body, purpose="notice",
                                     schedule_id=schedule_id, hold=hold)

    def _new_task(self, row: dict) -> str:
        tid = new_task_id()
        sid = self.history.new_session(tid)
        version = self.settings.get("prompts.task_version")
        mode = current_mode(self.settings)
        drawer = Drawer.parse(row["drawer"])
        schedule_id = row["id"]
        text = row["task_text"]
        self.tasks.create(
            sid, text.splitlines()[0][:TITLE_CHARS], "schedule", task_id=tid,
            drawer=drawer, drawer_basis="source", prompt_version=version,
            open_groups=task_groups(self.settings, version, drawer, mode=mode),
            caps=self.settings.get("limits.task_default"), origin=Origin.SCHEDULED, schedule_id=schedule_id,
            persona_id="pe_me", mode=mode, **current_controls(self.settings))
        self.history.append(sid, EntryKind.USER_MESSAGE,
                            {"text": text, "files": [], "schedule_revision": row["rev"]},
                            role="user", channel="schedule")
        summary = self.summaries.latest(drawer, schedule_id=schedule_id)
        summary_text = "（第一次）"
        summary_task = None
        items = []
        if summary:
            summary_text = f"做了：{summary['done']}；停在：{summary['stopped_at']}；没定的：{summary['open_points']}"
            summary_task = summary["task_id"]
            items.append({"kind": "summary", "id": summary_task, "line": summary_text})
        notes = [note for note in self.notes.for_schedule(schedule_id, limits.LAYER2_NOTES, limits.LAYER2_NOTE_CHARS)
                 if note.drawer == drawer]
        note_items = [{"kind": "note", "id": note.id, "line": f"{note.topic}：{note.content}"} for note in notes]
        items.extend(note_items)
        notes_text = "\n".join(f"- {item['line']}" for item in note_items) or "（没有）"
        note = Layer2(builtin.NOTE_SCHEDULE_RUN.format(
            text=row["text"], summary=summary_text, notes=notes_text),
            (), tuple(note.id for note in notes), summary_task, tuple(items))
        self.history.append(sid, EntryKind.SYSTEM_NOTE, {**note.note_content(), "schedule_revision": row["rev"]},
                            role="system")
        self.conn.executemany(
            "INSERT OR IGNORE INTO context_ledger(task_id, kind, object_id, at) VALUES (?,?,?,?)",
            [(tid, item["kind"], item["id"], now_iso()) for item in items])
        return tid

    def _record(self, sid: str, due: float, status: str, task_id: str | None = None) -> bool:
        cur = self.conn.execute(
            "INSERT INTO schedule_runs(schedule_id, due_at, status, task_id, at) VALUES (?,?,?,?,?) "
            "ON CONFLICT (schedule_id, due_at) DO NOTHING", (sid, due, status, task_id, now_iso()))
        return cur.rowcount == 1

    def _advance(self, row: dict, due: float | None) -> None:
        status = "active" if due is not None else "finished"
        self.conn.execute("UPDATE schedules SET next_due_at=?, status=?, updated_at=? WHERE id=?",
                          (due, status, now_iso(), row["id"]))

    def _dispatch(self, sid: str, now: float, tz) -> _EFFECT:
        with transaction(self.conn):
            row = self.schedules.get(sid)
            if not row or row["status"] != "active" or row["next_due_at"] is None or row["next_due_at"] > now:
                return None, None
            due = row["next_due_at"]
            paused = bool(self.settings.get("system.paused_all"))
            rule = row["rule"]
            while due is not None and (now - due > limits.MISSED_GRACE_S or (paused and due <= now)):
                self._record(sid, due, "missed")
                following = rules.next_due(rule, datetime.fromtimestamp(due, tz))
                due = following.timestamp() if following is not None else None

            tid = oid = None
            if due is not None and due <= now:
                if self._active_run(sid):
                    self._record(sid, due, "skipped_overlap")
                elif row["kind"] == "reminder":
                    if self._record(sid, due, "reminded"):
                        oid = self._notice("schedule.reminder", text=row["text"], schedule_id=sid)
                elif self._record(sid, due, "started"):
                    tid = self._new_task(row)
                    self.conn.execute("UPDATE schedule_runs SET task_id=? WHERE schedule_id=? AND due_at=?",
                                      (tid, sid, due))
                following = rules.next_due(rule, datetime.fromtimestamp(due, tz))
                due = following.timestamp() if following is not None else None
            self._advance(row, due)
        return tid, oid

    async def tick(self) -> list[str]:
        now, tz = self.clock(), rules.local_tz()
        ids = [row[0] for row in self.conn.execute(
            "SELECT id FROM schedules WHERE status='active' AND next_due_at<=? ORDER BY next_due_at, rowid", (now,))]
        started = []
        for sid in ids:
            effect = self._dispatch(sid, now, tz)
            if tid := await self.publish_catch_up(effect):
                started.append(tid)
        return started

    def _times(self, due_times: list[float]) -> str:
        tz = rules.local_tz()
        return t("schedule.time_separator").join(fmt_datetime(datetime.fromtimestamp(due, tz)) for due in due_times)

    async def tell_missed(self) -> int:
        with transaction(self.conn):
            if self.settings.get("system.paused_all"):
                return 0
            missed = self.conn.execute(
                "SELECT r.id, s.id, s.text, r.due_at, s.status FROM schedule_runs r "
                "JOIN schedules s ON s.id=r.schedule_id WHERE r.status='missed' AND r.told=0 "
                "ORDER BY s.created_at, s.rowid, r.due_at").fetchall()
            groups: dict[str, tuple[str, list[float]]] = {}
            count = 0
            for _, sid, text, due, status in missed:
                if status != "deleted":
                    groups.setdefault(sid, (text, []))[1].append(due)
                    count += 1
            oid = None
            if groups:
                items = [t("schedule.missed_item", n=n, what=text[:limits.SCHEDULE_NOTICE_CHARS], times=self._times(times))
                         for n, (text, times) in enumerate(groups.values(), 1)]
                oid = self._notice("schedule.missed", source_ids=list(groups), items="\n".join(items))
                self.lists.save("missed", None, [f"schedule:{sid}" for sid in groups])
            self.conn.executemany("UPDATE schedule_runs SET told=1 WHERE id=?", [(row[0],) for row in missed])
        if oid is not None:
            await self.notifier.announce(oid)
        return count

    def skipped_line(self, task_id: str) -> dict | None:
        with transaction(self.conn):
            skipped = self.conn.execute(
                "SELECT r.id, r.due_at FROM schedule_runs r JOIN tasks t ON t.schedule_id=r.schedule_id "
                "WHERE t.id=? AND t.origin='scheduled' AND r.status='skipped_overlap' AND r.told=0 "
                "ORDER BY r.due_at", (task_id,)).fetchall()
            if not skipped:
                return None
            self.conn.executemany("UPDATE schedule_runs SET told=1 WHERE id=?", [(rid,) for rid, _ in skipped])
            return {"text_key": "deliver.skipped_runs", "params": {"times": self._times([due for _, due in skipped])}}

    async def publish_catch_up(self, effect: _EFFECT) -> str | None:
        tid, oid = effect
        if tid:
            self.wake()
        if oid is not None:
            await self.notifier.announce(oid)
        return tid

    def catch_up_in_txn(self, schedule_id: str, n: int | str = "?") -> _EFFECT:
        with transaction(self.conn):
            row = self.schedules.get(schedule_id)
            if row is None or row["status"] not in ("active", "paused", "finished"):
                return None, self._notice("schedule.catch_up_gone", n=n)
            if self._active_run(schedule_id):
                return None, self._notice("schedule.still_running", n=n)
            tid = oid = None
            if row["kind"] == "reminder":
                oid = self._notice("schedule.reminder", text=row["text"], schedule_id=schedule_id, hold=False)
                status = "reminded"
            else:
                tid = self._new_task(row)
                status = "started"
            due = self.clock()
            while not self._record(schedule_id, due, status, tid):
                due = math.nextafter(due, math.inf)
            self.conn.execute("UPDATE schedule_runs SET told=1 WHERE schedule_id=? AND status='missed'",
                              (schedule_id,))
        return tid, oid

    async def catch_up(self, schedule_id: str, n: int | str = "?") -> str | None:
        return await self.publish_catch_up(self.catch_up_in_txn(schedule_id, n=n))

    async def run_forever(self) -> None:
        starting = True
        while True:
            try:
                await self.tick()
                if starting:
                    await self.tell_missed()
                    starting = False
            except Exception as err:
                log_event(log, "schedule.tick_failed", error_type=type(err).__name__)
            try:
                await self.notifier.push_due()
            except Exception as err:
                log_event(log, "schedule.push_failed", error_type=type(err).__name__)
            await asyncio.sleep(limits.SCHEDULE_TICK_S)
