"""Content-bound outbound approvals with epoch versioning and expiry."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from megent.db import now_iso, transaction
from megent.harness.actions import OUTBOUND_KINDS, ActionLedger, content_sha256
from megent.harness.limits import APPROVAL_VALID_S
from megent.harness.payloads import PayloadMissing, Payloads

_COLS = (
    "id, action_id, card_id, binding_sha256, epoch, status, void_reason, "
    "approved_at, expires_at, decided_via, created_at, stop_requested_at, scope_epoch"
)


def _row_dict(row: tuple) -> dict[str, Any]:
    return dict(zip(_COLS.split(", "), row, strict=True))


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _parse_iso(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def binding_sha256(kind: str, account: str, content: dict[str, Any] | str, epoch: int) -> str:
    """Compute binding digest tying approval to action kind, account, canonical content digest, and epoch."""
    c_hash = content if isinstance(content, str) else content_sha256(kind, content)
    encoded = json.dumps([kind, account, c_hash, epoch], ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def void_open_actions_in_txn(conn: sqlite3.Connection, task_id: str | None) -> tuple[list[str], int]:
    """Pure-SQL stop hook: void open outbound approvals/actions and mark running ones stop-requested."""
    placeholders = ",".join("?" for _ in OUTBOUND_KINDS)
    task_filter = " AND a.task_id = ?" if task_id is not None else ""
    args: tuple[Any, ...] = (*OUTBOUND_KINDS, task_id) if task_id is not None else OUTBOUND_KINDS
    at = now_iso()

    with transaction(conn):
        rows = conn.execute(
            f"SELECT ap.id, ap.card_id FROM approvals ap"
            f" JOIN actions a ON a.id = ap.action_id"
            f" WHERE a.kind IN ({placeholders}) AND ap.status IN ('pending', 'approved'){task_filter}",
            args,
        ).fetchall()
        ap_ids = [r[0] for r in rows]
        card_ids = list(dict.fromkeys(r[1] for r in rows if r[1]))
        if ap_ids:
            ap_ph = ",".join("?" for _ in ap_ids)
            conn.execute(
                f"UPDATE approvals SET status='void', void_reason='task_stopped' WHERE id IN ({ap_ph})",
                tuple(ap_ids),
            )
        if card_ids:
            c_ph = ",".join("?" for _ in card_ids)
            conn.execute(
                f"UPDATE cards SET status='void' WHERE id IN ({c_ph}) AND status='open'",
                tuple(card_ids),
            )

        action_task_filter = " AND task_id = ?" if task_id is not None else ""
        cur = conn.execute(
            f"UPDATE actions SET status='void', receipt='task_stopped', updated_at=?"
            f" WHERE kind IN ({placeholders}) AND status IN ('prepared', 'approved'){action_task_filter}",
            (at, *args),
        )
        voided_actions = cur.rowcount

        conn.execute(
            f"UPDATE approvals SET stop_requested_at = COALESCE(stop_requested_at, ?)"
            f" WHERE status='used' AND action_id IN ("
            f"   SELECT id FROM actions WHERE kind IN ({placeholders}){action_task_filter}"
            f" )",
            (at, *args),
        )
    return card_ids, voided_actions


class ApprovalStore:
    """Manages approval creation, verification, transactional claiming, and voiding."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        settings,
        ledger: ActionLedger,
        payloads: Payloads,
        clock=time.time,
    ) -> None:
        self.conn = conn
        self.settings = settings
        self.ledger = ledger
        self._payloads = payloads
        self.clock = clock

    def binding(self, action_id: int) -> str:
        action = self.ledger.get(action_id)
        kind = action["kind"]
        account = action["account"]
        c_hash = self._payloads.sha256(kind, action_id)
        epoch = int(self.settings.get("approval.epoch") or 0)
        return binding_sha256(kind, account, c_hash, epoch)

    def _epoch(self) -> int:
        return int(self.settings.get("approval.epoch") or 0)

    def open_in_txn(self, action_id: int, card_id: str) -> int:
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE approvals SET status='void', void_reason='superseded'"
                " WHERE action_id=? AND status IN ('pending', 'approved')",
                (action_id,),
            )
            b_hash = self.binding(action_id)
            epoch = self._epoch()
            cur = self.conn.execute(
                "INSERT INTO approvals (action_id, card_id, binding_sha256, epoch, status, created_at)"
                " VALUES (?, ?, ?, ?, 'pending', ?)",
                (action_id, card_id, b_hash, epoch, _iso(self.clock())),
            )
            return int(cur.lastrowid)

    def approve_in_txn(self, card_id: str, via: str, scope_epoch: int | None = None) -> int | None:
        with transaction(self.conn):
            row = self.conn.execute(
                "SELECT id, action_id FROM approvals WHERE card_id=? AND status='pending' ORDER BY id DESC LIMIT 1",
                (card_id,),
            ).fetchone()
            if row is None:
                return None
            apid, aid = int(row[0]), int(row[1])
            now = self.clock()
            cur = self.conn.execute(
                "UPDATE approvals SET status='approved', approved_at=?, expires_at=?, decided_via=?, scope_epoch=?"
                " WHERE id=? AND status='pending'",
                (_iso(now), _iso(now + APPROVAL_VALID_S), via, scope_epoch, apid),
            )
            if cur.rowcount != 1:
                return None
            self.ledger.mark_approved(aid, card_id)
            return apid

    def decide_in_txn(self, card_id: str, status: str, via: str) -> int | None:
        if status not in ("declined", "edit"):
            raise ValueError(f"unsupported decision status: {status!r}")
        with transaction(self.conn):
            row = self.conn.execute(
                "SELECT id, action_id FROM approvals WHERE card_id=? AND status IN ('pending', 'approved')"
                " ORDER BY id DESC LIMIT 1",
                (card_id,),
            ).fetchone()
            if row is None:
                return None
            apid, aid = int(row[0]), int(row[1])
            cur = self.conn.execute(
                "UPDATE approvals SET status=?, decided_via=? WHERE id=? AND status IN ('pending', 'approved')",
                (status, via, apid),
            )
            if cur.rowcount != 1:
                return None
            self.ledger.mark_void(aid, status)
            return apid

    def check(self, approval_id: int) -> str | None:
        row = self.for_id(approval_id)
        if row is None:
            return "void"
        status = row["status"]
        if status == "void":
            return row["void_reason"] or "void"
        if status != "approved":
            return status
        if row["epoch"] != self._epoch():
            return "settings"
        action = self.ledger.get(row["action_id"])
        task_row = self.conn.execute("SELECT state FROM tasks WHERE id=?", (action["task_id"],)).fetchone()
        if task_row is not None and task_row[0] == "cancelled":
            return "task_stopped"
        try:
            current_binding = self.binding(row["action_id"])
        except PayloadMissing:
            return "changed"
        if current_binding != row["binding_sha256"]:
            return "changed"
        if row["expires_at"] is not None and self.clock() > _parse_iso(row["expires_at"]):
            return "expired"
        return None

    def claim_in_txn(
        self,
        approval_id: int,
        extra_check: Callable[[dict[str, Any]], str | None] | None = None,
    ) -> str | None:
        with transaction(self.conn):
            if self.settings.get("system.paused_all"):
                return "paused"
            err = self.check(approval_id)
            if err is not None:
                return err
            row = self.for_id(approval_id)
            assert row is not None
            if extra_check is not None:
                extra_err = extra_check(row)
                if extra_err is not None:
                    return extra_err
            cur = self.conn.execute(
                "UPDATE approvals SET status='used' WHERE id=? AND status='approved'",
                (approval_id,),
            )
            if cur.rowcount != 1:
                return "used"
            if not self.ledger.mark_sent(row["action_id"]):
                return "void"
            return None

    def void_used_in_txn(self, approval_id: int, reason: str) -> str | None:
        with transaction(self.conn):
            row = self.conn.execute(
                "SELECT action_id, card_id FROM approvals WHERE id=? AND status='used'",
                (approval_id,),
            ).fetchone()
            if row is None:
                return None
            aid, cid = int(row[0]), str(row[1])
            cur = self.conn.execute(
                "UPDATE approvals SET status='void', void_reason=? WHERE id=? AND status='used'",
                (reason, approval_id),
            )
            if cur.rowcount != 1:
                return None
            self.ledger.mark_void_unsent(aid, reason)
            return cid

    def unuse_in_txn(self, approval_id: int) -> bool:
        with transaction(self.conn):
            row = self.conn.execute(
                "SELECT action_id, stop_requested_at FROM approvals WHERE id=? AND status='used'",
                (approval_id,),
            ).fetchone()
            if row is None:
                return False
            aid, stop_req = int(row[0]), row[1]
            if stop_req is not None:
                self.conn.execute(
                    "UPDATE approvals SET status='void', void_reason='task_stopped' WHERE id=?",
                    (approval_id,),
                )
                self.ledger.mark_void_unsent(aid, "task_stopped")
                return False
            cur = self.conn.execute(
                "UPDATE approvals SET status='approved' WHERE id=? AND status='used'",
                (approval_id,),
            )
            if cur.rowcount != 1:
                return False
            self.ledger.unsend(aid, "connect")
            return True

    def _void_rows(self, rows: list[tuple[int, int, str]], reason: str) -> list[str]:
        card_ids: list[str] = []
        with transaction(self.conn):
            for apid, aid, cid in rows:
                cur = self.conn.execute(
                    "UPDATE approvals SET status='void', void_reason=?"
                    " WHERE id=? AND status IN ('pending', 'approved')",
                    (reason, apid),
                )
                if cur.rowcount == 1:
                    self.ledger.mark_void(aid, reason)
                    if cid and cid not in card_ids:
                        card_ids.append(cid)
        return card_ids

    def void_in_txn(self, approval_id: int, reason: str) -> list[str]:
        row = self.conn.execute(
            "SELECT id, action_id, card_id FROM approvals WHERE id=? AND status IN ('pending', 'approved')",
            (approval_id,),
        ).fetchall()
        return self._void_rows([(int(r[0]), int(r[1]), r[2]) for r in row], reason)

    def void_for_task_in_txn(self, task_id: str, reason: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT ap.id, ap.action_id, ap.card_id FROM approvals ap"
            " JOIN actions a ON a.id = ap.action_id"
            " WHERE a.task_id=? AND ap.status IN ('pending', 'approved') ORDER BY ap.id",
            (task_id,),
        ).fetchall()
        return self._void_rows([(int(r[0]), int(r[1]), r[2]) for r in rows], reason)

    def void_open_of_kind_in_txn(self, kind: str, reason: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT ap.id, ap.action_id, ap.card_id FROM approvals ap"
            " JOIN actions a ON a.id = ap.action_id"
            " WHERE a.kind=? AND ap.status IN ('pending', 'approved') ORDER BY ap.id",
            (kind,),
        ).fetchall()
        return self._void_rows([(int(r[0]), int(r[1]), r[2]) for r in rows], reason)

    def bump_epoch_in_txn(self) -> int:
        with transaction(self.conn):
            nxt = self._epoch() + 1
            self.settings.set("approval.epoch", nxt)
            return nxt

    def expired(self) -> list[int]:
        now = self.clock()
        rows = self.conn.execute(
            "SELECT id, expires_at FROM approvals WHERE status='approved' AND expires_at IS NOT NULL ORDER BY id",
        ).fetchall()
        return [int(r[0]) for r in rows if now > _parse_iso(r[1])]

    def for_card(self, card_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            f"SELECT {_COLS} FROM approvals WHERE card_id=? ORDER BY id DESC LIMIT 1",
            (card_id,),
        ).fetchone()
        return _row_dict(row) if row is not None else None

    def for_id(self, approval_id: int) -> dict[str, Any] | None:
        row = self.conn.execute(f"SELECT {_COLS} FROM approvals WHERE id=?", (approval_id,)).fetchone()
        return _row_dict(row) if row is not None else None
