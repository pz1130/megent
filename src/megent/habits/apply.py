"""Apply approved habits to a matching task and honor per-task exceptions."""
from __future__ import annotations

from megent.db import now_iso, transaction
from megent.drawers import visible_drawers
from megent.habits.scene import describe, habit_fits, rows_as_dicts
from megent.harness.turns import StepAdd
from megent.history.store import EntryKind, HistoryStore
from megent.memory.store import Record
from megent.personas import DEFAULT_PERSONA
from megent.secrets.redact import Redactor
from megent.tasks.store import TERMINAL

from megent.prompts import builtin
from megent.prompts.builtin import NOTE_HABIT_SKIP as HABIT_SKIP_NOTE
_TERMINAL = tuple(str(state) for state in TERMINAL)


class HabitApplier:
    def __init__(self, conn, memory, history: HistoryStore | None = None):
        self.conn = conn
        self.memory = memory
        self.history = history if history is not None else HistoryStore(conn, Redactor())

    def _rows(self, drawer: str | None, *, persona: str = DEFAULT_PERSONA) -> list[dict]:
        return rows_as_dicts(self.conn.execute(
            "SELECT h.*, m.content, m.version FROM habits h JOIN memory_records m ON m.id=h.record_id"
            " WHERE (? IS NULL OR h.drawer IN (?, 'both')) AND h.persona_id=? AND m.persona_id=h.persona_id"
            " AND m.drawer=h.drawer AND m.status='active' AND m.type='habit'"
            " AND (m.valid_to IS NULL OR substr(m.valid_to,1,10)>=?)"
            " ORDER BY h.evidence DESC, h.created_at, h.record_id",
            (drawer, drawer, persona, now_iso()[:10])))

    def rows(self, drawer: str | None = None, *, persona: str = DEFAULT_PERSONA) -> list[dict]:
        return [{**row, "context": describe(row)} for row in self._rows(drawer, persona=persona)]

    def context(self, record_id: str) -> str:
        rows = rows_as_dicts(self.conn.execute("SELECT * FROM habits WHERE record_id=?", (record_id,)))
        return describe(rows[0]) if rows else ""

    def matching(self, task_id, drawer, *, persona: str = DEFAULT_PERSONA) -> list[Record]:
        profiles = rows_as_dicts(self.conn.execute("SELECT * FROM task_profiles WHERE task_id=?", (task_id,)))
        if not profiles:
            return []
        profile = profiles[0]
        skipped = {row[0] for row in self.conn.execute("""
            WITH RECURSIVE chain(id) AS (
                SELECT ? UNION
                SELECT t.follows_task FROM tasks t JOIN chain c ON t.id=c.id WHERE t.follows_task IS NOT NULL
            )
            SELECT record_id FROM habit_skips WHERE task_id IN chain
        """, (task_id,))}
        return self.memory.get_many(
            row["record_id"] for row in self._rows(drawer, persona=persona)
            if not row["paused"] and row["record_id"] not in skipped and habit_fits(row, profile))

    def mark_used(self, task_id, record_ids) -> None:
        at = now_iso()
        record_ids = list(record_ids)
        with transaction(self.conn):
            self.conn.executemany("UPDATE habits SET last_used_at=? WHERE record_id=?",
                                  [(at, record_id) for record_id in record_ids])
            self.conn.executemany(
                "INSERT OR IGNORE INTO context_ledger (task_id, kind, object_id, at) VALUES (?,'habit',?,?)",
                [(task_id, record_id, at) for record_id in record_ids])

    def skip(self, task_id, record_id) -> None:
        with transaction(self.conn):
            self.conn.execute("""
                WITH RECURSIVE descendants(id) AS (
                    SELECT ? UNION
                    SELECT t.id FROM tasks t JOIN descendants d ON t.follows_task=d.id
                )
                INSERT OR IGNORE INTO habit_skips (task_id, record_id)
                SELECT id, ? FROM tasks WHERE id IN descendants AND (id=? OR state NOT IN (?,?,?))
            """, (task_id, record_id, task_id, *_TERMINAL))

    def pause(self, record_id: str) -> bool:
        with transaction(self.conn):
            updated = self.conn.execute("UPDATE habits SET paused=1 WHERE record_id=?", (record_id,))
            if updated.rowcount == 0:
                return False
            for task_id, in self.conn.execute(
                "SELECT t.id FROM tasks t JOIN context_ledger l ON l.task_id=t.id"
                " WHERE l.kind='habit' AND l.object_id=? AND t.state NOT IN (?,?,?)", (record_id, *_TERMINAL)
            ).fetchall():
                self.skip(task_id, record_id)
        return True

    def step_hook(self, lease, cfg) -> StepAdd | None:
        notes = []
        with transaction(self.conn):
            rows = self.conn.execute(
                "SELECT s.record_id, m.content FROM habit_skips s"
                " LEFT JOIN context_ledger l ON l.task_id=s.task_id AND l.object_id=s.record_id AND l.kind='habit'"
                " LEFT JOIN memory_records m ON m.id=l.object_id AND m.status='active' AND m.drawer IN (?,?)"
                " WHERE s.task_id=? AND s.noted=0 ORDER BY s.record_id",
                (*visible_drawers(cfg.drawer), lease.task_id)).fetchall()
            if not rows:
                return None
            for record_id, content in rows:
                if content:
                    note = builtin.NOTE_HABIT_SKIP.format(practice=content)
                    self.history.append(cfg.session_id, EntryKind.SYSTEM_NOTE, {"text": note, "skipped_habit_id": record_id},
                                   role="system")
                    notes.append(note)
                self.conn.execute("UPDATE habit_skips SET noted=1 WHERE task_id=? AND record_id=?",
                                  (lease.task_id, record_id))
        return StepAdd(notes=notes) if notes else None
