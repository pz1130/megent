"""Audit log and safe undo for weekly tidy-up changes."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable

from megent.db import now_iso, transaction
from megent.memory.store import RecordStatus


def _short(text: str, limit: int = 32) -> str:
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1] + "…"


class TidyChanges:
    """Records every automatic or model-assisted tidy mutation and supports stale-safe undo."""

    def __init__(self, conn: sqlite3.Connection, memory, notes) -> None:
        self._conn = conn
        self._memory = memory
        self._notes = notes

    def record_in_txn(
        self,
        run_id: int,
        kind: str,
        target: str,
        before: dict,
        after: dict,
        basis: Iterable[int | str] = (),
    ) -> int:
        cur = self._conn.execute(
            "INSERT INTO tidy_changes (run_id, kind, target, before, after, basis, undone_at, created_at) "
            "VALUES (?,?,?,?,?,?,NULL,?)",
            (
                run_id,
                kind,
                target,
                json.dumps(before, ensure_ascii=False),
                json.dumps(after, ensure_ascii=False),
                json.dumps(list(basis), ensure_ascii=False),
                now_iso(),
            ),
        )
        return int(cur.lastrowid)

    def for_run(self, run_id: int) -> list[dict]:
        rows = self._conn.execute(
            "SELECT id, run_id, kind, target, before, after, basis, undone_at, created_at "
            "FROM tidy_changes WHERE run_id=? ORDER BY id ASC",
            (run_id,),
        ).fetchall()
        return [
            {
                "id": r[0],
                "run_id": r[1],
                "kind": r[2],
                "target": r[3],
                "before": json.loads(r[4]),
                "after": json.loads(r[5]),
                "basis": json.loads(r[6]),
                "undone_at": r[7],
                "created_at": r[8],
            }
            for r in rows
        ]

    def latest_run(self, drawer: str | None = None) -> int | None:
        row = self._conn.execute(
            "SELECT r.id FROM weekly_runs r "
            "WHERE (? IS NULL OR r.drawer=?) "
            "  AND (r.status='done' OR r.tidy_done=1 OR EXISTS (SELECT 1 FROM tidy_changes c WHERE c.run_id=r.id)) "
            "ORDER BY COALESCE(r.finished_at, r.started_at) DESC, r.id DESC LIMIT 1",
            (drawer, drawer),
        ).fetchone()
        return int(row[0]) if row else None

    def undo(self, change_id: int) -> str:
        """Undo a single change row; returns 'undone', 'stale', or 'already'."""
        with transaction(self._conn):
            row = self._conn.execute(
                "SELECT kind, target, before, after, undone_at FROM tidy_changes WHERE id=?",
                (change_id,),
            ).fetchone()
            if row is None:
                raise KeyError(change_id)
            kind, target, before_json, after_json, undone_at = row
            if undone_at is not None:
                return "already"
            before = json.loads(before_json)
            after = json.loads(after_json)

            if kind == "merge":
                if not self._undo_memory_merge(change_id, before, after):
                    return "stale"
            elif kind == "memory_update":
                if not self._undo_memory_update(change_id, before, after):
                    return "stale"
            elif kind == "note_merge":
                if not self._undo_note_merge(before, after):
                    return "stale"
            elif kind in ("note_retire", "note_void", "note_update", "disable_ref"):
                if not self._undo_single_note(before, after):
                    return "stale"
            elif kind == "fix_ref":
                return "stale"
            else:
                return "stale"

            self._conn.execute(
                "UPDATE tidy_changes SET undone_at=? WHERE id=?",
                (now_iso(), change_id),
            )
            return "undone"

    def _memory_state(self, record_id: str) -> tuple[int, str, str] | None:
        row = self._conn.execute(
            "SELECT version, status, content FROM memory_records WHERE id=?",
            (record_id,),
        ).fetchone()
        if row is None:
            return None
        return int(row[0]), str(row[1]), str(row[2])

    def _undo_memory_merge(self, change_id: int, before: dict, after: dict) -> bool:
        keep_id = after["keep_id"]
        drop_id = after["drop_id"]
        kstate = self._memory_state(keep_id)
        dstate = self._memory_state(drop_id)
        if kstate is None or dstate is None:
            return False
        if kstate[1] == str(RecordStatus.DELETED) or dstate[1] == str(RecordStatus.DELETED):
            return False
        if (kstate[0], kstate[1]) != (after["keep_version"], after["keep_status"]):
            return False
        if (dstate[0], dstate[1]) != (after["drop_version"], after["drop_status"]):
            return False
        added_ords = before.get("added_ords") or ()
        if added_ords:
            self._memory.remove_sources(f"tidy_undo:{change_id}:src", keep_id, added_ords, "tidy_undo")
        self._memory.set_status(
            f"tidy_undo:{change_id}:drop",
            drop_id,
            after["drop_version"],
            RecordStatus(before["drop_status"]),
            "tidy_undo",
        )
        return True

    def _undo_memory_update(self, change_id: int, before: dict, after: dict) -> bool:
        rid = after["record_id"]
        state = self._memory_state(rid)
        if state is None or state[1] == str(RecordStatus.DELETED):
            return False
        if (state[0], state[1]) != (after["version"], after["status"]):
            return False
        res = self._memory.update(
            f"tidy_undo:{change_id}:upd",
            rid,
            expected_version=state[0],
            changes={"content": before["content"]},
            reason="tidy_undo",
        )
        added_ords = before.get("added_ords") or ()
        if added_ords:
            self._memory.remove_sources(f"tidy_undo:{change_id}:src", rid, added_ords, "tidy_undo")
        _ = res
        return True

    def _note_state(self, note_id: str) -> tuple[int, str] | None:
        row = self._conn.execute("SELECT version, status FROM work_notes WHERE id=?", (note_id,)).fetchone()
        if row is None:
            return None
        return int(row[0]), str(row[1])

    def _undo_note_merge(self, before: dict, after: dict) -> bool:
        keep_id = after["keep_id"]
        drop_id = after["drop_id"]
        kstate = self._note_state(keep_id)
        dstate = self._note_state(drop_id)
        if kstate is None or dstate is None:
            return False
        if kstate[1] == "deleted" or dstate[1] == "deleted":
            return False
        if kstate != (after["keep_version"], after["keep_status"]):
            return False
        if dstate != (after["drop_version"], after["drop_status"]):
            return False
        self._notes.restore_tidy(
            keep_id,
            status=before["keep_status"],
            content=before["keep_content"],
            basis=before["keep_basis"],
            remove_event_ids=before.get("added_event_ids") or (),
        )
        self._notes.restore_tidy(
            drop_id,
            status=before["drop_status"],
            content=before["drop_content"],
        )
        return True

    def _undo_single_note(self, before: dict, after: dict) -> bool:
        nid = after["note_id"]
        state = self._note_state(nid)
        if state is None or state[1] == "deleted":
            return False
        if state != (after["version"], after["status"]):
            return False
        self._notes.restore_tidy(
            nid,
            status=before["status"],
            content=before["content"],
        )
        return True

    def describe(self, change: dict) -> str:
        kind = change["kind"]
        before = change["before"]
        after = change["after"]
        if kind == "merge":
            return f'合并了记忆：“{_short(before.get("keep_content", ""))}”'
        if kind == "memory_update":
            return f'更新了记忆：“{_short(before.get("content", ""))}” → “{_short(after.get("content", ""))}”'
        if kind == "note_merge":
            return f'合并了笔记：“{_short(before.get("keep_content", ""))}”'
        if kind == "note_retire":
            return f'退休了笔记：“{_short(before.get("content", ""))}”'
        if kind == "note_void":
            return f'作废了笔记：“{_short(before.get("content", ""))}”'
        if kind == "note_update":
            return f'更新了笔记：“{_short(before.get("content", ""))}” → “{_short(after.get("content", ""))}”'
        if kind == "disable_ref":
            return f'停用了引用失效的笔记：“{_short(before.get("content", ""))}”'
        if kind == "fix_ref":
            return "重生成了人物速写（清理失效引用）"
        return str(kind)
