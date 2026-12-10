"""Skill usage queries, delivery footer lines, and repeated-work skill hints."""
from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from megent.db import transaction
from megent.harness.limits import SKILL_HINT_MIN_SAME
from megent.outbox import OutgoingKind


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat(timespec="seconds")


def used_foreign_skill(conn, task_id: str) -> bool:
    """Return True if `task_id` or any ancestor along `follows_task` used a skill with `from_others=1`."""
    row = conn.execute(
        "WITH RECURSIVE chain(id) AS ("
        "  SELECT ? "
        "  UNION ALL "
        "  SELECT t.follows_task FROM tasks t JOIN chain c ON t.id = c.id WHERE t.follows_task IS NOT NULL"
        ") "
        "SELECT 1 FROM skill_uses u JOIN chain c ON u.task_id = c.id WHERE u.from_others = 1 LIMIT 1",
        (task_id,),
    ).fetchone()
    return row is not None


def used_line_for(conn) -> Callable[[str], dict[str, Any] | None]:
    """Return a Footer callback listing skills used by `task_id` itself in first-used order."""

    def _line(task_id: str) -> dict[str, Any] | None:
        rows = conn.execute(
            "SELECT name FROM skill_uses WHERE task_id=? ORDER BY id ASC",
            (task_id,),
        ).fetchall()
        seen: list[str] = []
        for (name,) in rows:
            s = str(name)
            if s and s not in seen:
                seen.append(s)
        if not seen:
            return None
        return {"text_key": "skill.export_footer_used", "params": {"names": "、".join(seen)}}

    return _line


def chain_root(conn, task_id: str) -> str:
    """Follow `follows_task` within the same drawer up to the root task ID."""
    rows = conn.execute(
        "WITH RECURSIVE chain(id, follows_task, drawer, depth) AS ("
        "  SELECT id, follows_task, drawer, 0 FROM tasks WHERE id=? "
        "  UNION ALL "
        "  SELECT t.id, t.follows_task, t.drawer, c.depth + 1 "
        "  FROM tasks t JOIN chain c ON t.id = c.follows_task AND t.drawer = c.drawer"
        ") "
        "SELECT id FROM chain ORDER BY depth DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    return str(rows[0]) if rows is not None else task_id


def _task_kind(conn, task_id: str) -> tuple[str, str, str] | None:
    row = conn.execute(
        "SELECT t.drawer, p.task_type, p.deliverable "
        "FROM tasks t JOIN task_profiles p ON p.task_id = t.id "
        "WHERE t.id = ?",
        (task_id,),
    ).fetchone()
    if row is None or not row[0] or not row[1] or not row[2]:
        return None
    return (str(row[0]), str(row[1]), str(row[2]))


def same_kind_done(conn, task_id: str) -> list[str]:
    """Return deduplicated `chain_root` IDs of completed tasks sharing `(drawer, task_type, deliverable)`, newest first."""
    kind = _task_kind(conn, task_id)
    if kind is None:
        return []
    drawer, task_type, deliverable = kind
    rows = conn.execute(
        "SELECT t.id, COALESCE(t.delivered_at, t.updated_at, t.created_at) AS ts "
        "FROM tasks t JOIN task_profiles p ON p.task_id = t.id "
        "WHERE t.drawer=? AND t.state='done' AND p.task_type=? AND p.deliverable=? "
        "ORDER BY ts DESC, t.rowid DESC",
        (drawer, task_type, deliverable),
    ).fetchall()
    roots: list[str] = []
    for tid, _ts in rows:
        root = chain_root(conn, str(tid))
        if root not in roots:
            roots.append(root)
    return roots


class SkillHints:
    def __init__(self, conn, notifier, clock=time.time) -> None:
        self._conn = conn
        self._notifier = notifier
        self._clock = clock

    async def on_unchanged(self, task_id: str) -> None:
        kind = _task_kind(self._conn, task_id)
        if kind is None:
            return
        drawer, task_type, deliverable = kind
        roots = same_kind_done(self._conn, task_id)
        if len(roots) < SKILL_HINT_MIN_SAME:
            return
        existing = self._conn.execute(
            "SELECT 1 FROM skill_hints WHERE drawer=? AND task_type=? AND deliverable=?",
            (drawer, task_type, deliverable),
        ).fetchone()
        if existing is not None:
            return

        oid: int | None = None
        now = _iso(self._clock())
        with transaction(self._conn):
            again = self._conn.execute(
                "SELECT 1 FROM skill_hints WHERE drawer=? AND task_type=? AND deliverable=?",
                (drawer, task_type, deliverable),
            ).fetchone()
            if again is not None:
                return
            self._conn.execute(
                "INSERT INTO skill_hints (drawer, task_type, deliverable, status, task_id, at)"
                " VALUES (?, ?, ?, 'hinted', ?, ?)",
                (drawer, task_type, deliverable, task_id, now),
            )
            if self._notifier is not None:
                oid = self._notifier.enqueue(
                    task_id,
                    OutgoingKind.TEXT,
                    {"text_key": "skill.export_footer_hint", "params": {}},
                    purpose="notice",
                    hold=False,
                )
        if oid is not None and self._notifier is not None:
            await self._notifier.announce(oid)

    def decline_in_txn(self, task_id: str) -> bool:
        kind = _task_kind(self._conn, task_id)
        if kind is None:
            return False
        drawer, task_type, deliverable = kind
        now = _iso(self._clock())
        self._conn.execute(
            "INSERT OR REPLACE INTO skill_hints (drawer, task_type, deliverable, status, task_id, at)"
            " VALUES (?, ?, ?, 'declined', ?, ?)",
            (drawer, task_type, deliverable, task_id, now),
        )
        return True
