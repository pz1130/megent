"""Evidence collector for weekly reflection."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

from megent.db import now_iso, transaction
from megent.harness.limits import NOTE_RETIRE_DAYS, REFLECT_EVIDENCE_MAX


def _parse_iso(ts: str) -> datetime:
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    dt = datetime.fromisoformat(ts)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class Evidence:
    """Stores deduplicated reflection evidence items per drawer."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def add(self, drawer: str, kind: str, ref: str, detail: dict) -> bool:
        with transaction(self._conn):
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO reflect_evidence (drawer, kind, ref, detail, created_at, used_run) "
                "VALUES (?,?,?,?,?,NULL)",
                (drawer, kind, ref, json.dumps(detail, ensure_ascii=False), now_iso()),
            )
            return cur.rowcount == 1

    def open(self, drawer: str, limit: int = REFLECT_EVIDENCE_MAX) -> list[dict]:
        rows = self._conn.execute(
            "SELECT id, drawer, kind, ref, detail, created_at "
            "FROM reflect_evidence WHERE drawer=? AND used_run IS NULL "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (drawer, limit),
        ).fetchall()
        return [
            {
                "id": int(r[0]),
                "drawer": r[1],
                "kind": r[2],
                "ref": r[3],
                "detail": json.loads(r[4]),
                "created_at": r[5],
            }
            for r in rows
        ]

    def mark_used_in_txn(self, ids: list[int], run_id: int) -> None:
        if not ids:
            return
        ph = ",".join("?" * len(ids))
        self._conn.execute(
            f"UPDATE reflect_evidence SET used_run=? WHERE id IN ({ph}) AND used_run IS NULL",
            (run_id, *ids),
        )

    def stale_prefs(self, drawer: str, now: float) -> int:
        cutoff_ts = now - NOTE_RETIRE_DAYS * 86400
        cutoff_dt = datetime.fromtimestamp(cutoff_ts, tz=timezone.utc)
        cutoff_iso = _utc_iso(cutoff_ts)

        recalled_90d: set[str] = set()
        for (hits_json,) in self._conn.execute(
            "SELECT hits FROM recall_log WHERE at>=?", (cutoff_iso,)
        ).fetchall():
            for item in json.loads(hits_json):
                rid = item.get("id")
                if isinstance(rid, str):
                    recalled_90d.add(rid)

        prefs = self._conn.execute(
            "SELECT id, block, content, created_at FROM memory_records "
            "WHERE persona_id='pe_me' AND drawer=? AND type='preference' AND status='active'",
            (drawer,),
        ).fetchall()

        newer_by_block: dict[str, list[str]] = {}
        old_candidates: list[tuple[str, str, str]] = []
        for rid, block, content, created_at in prefs:
            if _parse_iso(created_at) >= cutoff_dt:
                newer_by_block.setdefault(block, []).append(content)
            elif rid not in recalled_90d:
                old_candidates.append((rid, block, content))

        added = 0
        for rid, block, content in old_candidates:
            newer = newer_by_block.get(block)
            if not newer:
                continue
            if self.add(drawer, "stale_pref", f"record:{rid}", {"content": content, "newer": newer}):
                added += 1
        return added
