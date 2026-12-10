"""Durable action receipts (Stage 2 + Stage 3 outbound action ledger v2)."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from megent.db import now_iso, transaction
from megent.secrets.redact import Redactor

OUTBOUND_KINDS: tuple[str, ...] = ("mail_send", "mail_trash", "connector_call", "file_write",
                                   "computer_act", "computer_upload")
STAGE2_KINDS: tuple[str, ...] = ("mail_save_draft", "mail_move")

# 电脑动作只按这些字段算哈希（全部执行参数和图片哈希）；理由等说明文字不参与
_COMPUTER_FIELDS: dict[str, tuple[str, ...]] = {
    "computer_act": ("app", "window_id", "url", "drawer", "action", "keys", "x", "y", "x2", "y2",
                     "label", "role", "box", "fields_sha256", "shot_sha256", "raw_sha256", "crop_sha256",
                     "crop2_sha256", "native", "frame", "masks", "fields", "end", "focus_value"),
    "computer_upload": ("app", "url", "drawer", "panel_owner", "file", "name", "sha256", "size", "shot_sha256", "native", "owner_window",
                        "raw_sha256", "frame", "masks", "fields", "fields_sha256"),
}

_COLUMNS = (
    "id, task_id, generation, kind, account, target, idem_key, status, receipt, attempt, "
    "plan_step, channel, content, content_sha256, business_sha256, card_id, sent_at, created_at, updated_at"
)


def _action(row: tuple) -> dict[str, Any]:
    action = dict(zip(_COLUMNS.split(", "), row, strict=True))
    action["target"] = json.loads(action["target"])
    action["content"] = json.loads(action["content"]) if action["content"] is not None else None
    return action


def canonical_content(kind: str, content: dict[str, Any]) -> dict[str, Any]:
    """Normalize outbound action payload fields before hashing."""
    c = dict(content)
    if kind == "mail_send":
        c["to"] = sorted({str(x).strip().lower() for x in (c.get("to") or [])})
        c["cc"] = sorted({str(x).strip().lower() for x in (c.get("cc") or [])})
        atts = [
            {"name": str(a["name"]), "sha256": str(a["sha256"])}
            for a in (c.get("attachments") or [])
        ]
        c["attachments"] = sorted(atts, key=lambda a: (a["name"], a["sha256"]))
    elif kind == "mail_trash":
        acct = str(c.get("account") or "")
        items = list(c.get("items") or [])
        c["items"] = sorted(
            items,
            key=lambda it: (
                str(it.get("account") or acct),
                str(it.get("folder") or ""),
                int(it.get("uidvalidity") or 0),
                int(it.get("uid") or 0),
            ),
        )
    elif kind == "file_write":
        items = [dict(it) for it in (c.get("items") or [])]
        c["items"] = sorted(items, key=lambda it: str(it.get("to") or ""))
    elif kind in _COMPUTER_FIELDS:
        c = {k: c[k] for k in _COMPUTER_FIELDS[kind] if k in c}
    return c


def _hash_canonical(canonical: dict[str, Any]) -> str:
    encoded = json.dumps(canonical, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def content_sha256(kind: str, content: dict[str, Any]) -> str:
    """Return canonical SHA-256 hex digest of an outbound payload."""
    return _hash_canonical(canonical_content(kind, content))


def business_sha256(kind: str, content: dict[str, Any]) -> str:
    """Return canonical SHA-256 hex digest excluding generated transport IDs (Message-ID/References/From)."""
    c = canonical_content(kind, content)
    if kind == "mail_send":
        c = {k: v for k, v in c.items() if k not in ("message_id", "references", "from")}
    return _hash_canonical(c)


class ActionLedger:
    def __init__(self, conn: sqlite3.Connection, redactor: Redactor | None = None) -> None:
        self.conn = conn
        self._redactor = redactor if redactor is not None else Redactor()

    def _with_identity(self, target: dict[str, Any], account: str) -> dict[str, Any]:
        if "mailbox_identity" not in target:
            binding = self.conn.execute(
                "SELECT identity FROM mail_cache_accounts WHERE account=?", (account,),
            ).fetchone()
            if binding is not None:
                return {**target, "mailbox_identity": binding[0]}
        return target

    def prepare(self, task_id: str, generation: int, kind: str, account: str, target: dict,
                idem_key: str) -> int:
        with transaction(self.conn):
            at = now_iso()
            target = self._with_identity(target, account)
            self.conn.execute(
                "INSERT INTO actions(task_id,generation,kind,account,target,idem_key,status,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,'prepared',?,?) ON CONFLICT(idem_key) DO NOTHING",
                (task_id, generation, kind, account, json.dumps(target, ensure_ascii=False), idem_key, at, at),
            )
            return self.conn.execute("SELECT id FROM actions WHERE idem_key=?", (idem_key,)).fetchone()[0]

    def prepare_outbound(
        self,
        task_id: str,
        generation: int,
        kind: str,
        account: str,
        target: dict,
        content: dict,
        plan_step: int | None,
        channel: str,
        *,
        record_id: int | str | None = None,
    ) -> int:
        """Prepare an outbound action with hashed canonical content and redacted DB content copy."""
        c_hash = content_sha256(kind, content)
        b_hash = business_sha256(kind, content)
        if kind == "mail_send":
            existing = self.find_business(task_id, kind, b_hash)
            if existing is not None:
                return existing["id"]
            idem_key = f"{kind}:{task_id}:{b_hash}"
        else:
            if record_id is None:
                raise ValueError(f"record_id is required for outbound kind {kind!r}")
            idem_key = f"{kind}:{task_id}:{b_hash}:{record_id}"

        stored_target = self._with_identity(self._redactor.redact_obj(target), account)
        stored_content = self._redactor.redact_obj(content)
        with transaction(self.conn):
            at = now_iso()
            self.conn.execute(
                "INSERT INTO actions("
                "  task_id, generation, kind, account, target, idem_key, status,"
                "  plan_step, channel, content, content_sha256, business_sha256, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, 'prepared', ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(idem_key) DO NOTHING",
                (
                    task_id, generation, kind, account,
                    json.dumps(stored_target, ensure_ascii=False),
                    idem_key,
                    plan_step,
                    channel,
                    json.dumps(stored_content, ensure_ascii=False),
                    c_hash,
                    b_hash,
                    at, at,
                ),
            )
            return self.conn.execute("SELECT id FROM actions WHERE idem_key=?", (idem_key,)).fetchone()[0]

    def _change(self, action_id: int, status: str, prior: tuple[str, ...], receipt: str | None = None) -> bool:
        placeholders = ",".join("?" for _ in prior)
        with transaction(self.conn):
            result = self.conn.execute(
                f"UPDATE actions SET status=?,receipt=?,updated_at=? WHERE id=? AND status IN ({placeholders})",
                (status, receipt, now_iso(), action_id, *prior),
            )
            return result.rowcount == 1

    def mark_approved(self, action_id: int, card_id: str) -> bool:
        with transaction(self.conn):
            result = self.conn.execute(
                "UPDATE actions SET status='approved', card_id=?, updated_at=? WHERE id=? AND status='prepared'",
                (card_id, now_iso(), action_id),
            )
            return result.rowcount == 1

    def mark_void(self, action_id: int, why: str) -> bool:
        return self._change(action_id, "void", ("prepared", "approved"), why)

    def mark_void_unsent(self, action_id: int, why: str = "task_stopped") -> bool:
        """Void a sent-claimed action when send never left and cancellation was requested."""
        return self._change(action_id, "void", ("sent",), why)

    def mark_self_done(self, action_id: int, receipt: str) -> bool:
        return self._change(action_id, "self_done", ("prepared", "approved"), receipt)

    def mark_sent(self, action_id: int) -> bool:
        # Only the winner may send the action to the server.
        with transaction(self.conn):
            at = now_iso()
            result = self.conn.execute(
                "UPDATE actions SET status='sent', sent_at=?, updated_at=?"
                " WHERE id=? AND status IN ('prepared', 'approved')",
                (at, at, action_id),
            )
            return result.rowcount == 1

    def back_to_prepared(self, action_id: int) -> bool:
        with transaction(self.conn):
            result = self.conn.execute(
                "UPDATE actions SET status='prepared', updated_at=? WHERE id=? AND status='approved'",
                (now_iso(), action_id),
            )
            return result.rowcount == 1

    def unsend(self, action_id: int, why: str) -> bool:
        with transaction(self.conn):
            result = self.conn.execute(
                "UPDATE actions SET status='approved', receipt=?, sent_at=NULL, updated_at=?"
                " WHERE id=? AND status='sent'",
                (why, now_iso(), action_id),
            )
            return result.rowcount == 1

    def mark_ok(self, action_id: int, receipt: str | None = None) -> bool:
        return self._change(action_id, "ok", ("sent", "unknown"), receipt)

    def mark_failed(self, action_id: int, why: str) -> bool:
        return self._change(action_id, "failed", ("prepared", "sent", "unknown"), why)

    def mark_not_dispatched(self, action_id: int) -> bool:
        return self._change(action_id, "failed", ("prepared",), "not_dispatched")

    def mark_unknown(self, action_id: int, receipt: str | None = None) -> bool:
        return self._change(action_id, "unknown", ("sent", "unknown"), receipt)

    def mark_remedied(self, action_id: int, receipt: str | None = None) -> bool:
        """Mark a completed action as remedied/undone (e.g. restored after file writeback)."""
        return self._change(action_id, "remedied", ("ok",), receipt)

    def retry(self, action_id: int) -> bool:
        with transaction(self.conn):
            result = self.conn.execute(
                "UPDATE actions SET status='prepared',receipt=NULL,attempt=attempt+1,updated_at=? "
                "WHERE id=? AND status IN ('failed','prepared')", (now_iso(), action_id),
            )
            return result.rowcount == 1

    def reopen(self, action_id: int) -> bool:
        with transaction(self.conn):
            result = self.conn.execute(
                "UPDATE actions SET status='prepared', receipt=NULL, attempt=attempt+1, updated_at=? "
                "WHERE id=? AND status='void'",
                (now_iso(), action_id),
            )
            return result.rowcount == 1

    def get(self, action_id: int) -> dict[str, Any]:
        row = self.conn.execute(f"SELECT {_COLUMNS} FROM actions WHERE id=?", (action_id,)).fetchone()
        if row is None:
            raise KeyError(action_id)
        return _action(row)

    def by_key(self, idem_key: str) -> dict[str, Any] | None:
        row = self.conn.execute(f"SELECT {_COLUMNS} FROM actions WHERE idem_key=?", (idem_key,)).fetchone()
        return _action(row) if row is not None else None

    def find_business(self, task_id: str, kind: str, b_hash: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            f"SELECT {_COLUMNS} FROM actions WHERE task_id=? AND kind=? AND business_sha256=? ORDER BY id DESC LIMIT 1",
            (task_id, kind, b_hash),
        ).fetchone()
        return _action(row) if row is not None else None

    def sent_business_since(self, kind: str, b_hash: str, since_iso: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            f"SELECT {_COLUMNS} FROM actions"
            " WHERE kind=? AND business_sha256=? AND status IN ('sent','ok','unknown') AND sent_at >= ?"
            " ORDER BY id DESC LIMIT 1",
            (kind, b_hash, since_iso),
        ).fetchone()
        return _action(row) if row is not None else None

    def outbound_since(self, since_iso: str, drawer: str | None = None) -> list[dict[str, Any]]:
        placeholders = ",".join("?" for _ in OUTBOUND_KINDS)
        if drawer is None:
            rows = self.conn.execute(
                f"SELECT {_COLUMNS} FROM actions WHERE kind IN ({placeholders}) AND sent_at >= ?"
                " ORDER BY sent_at DESC, id DESC",
                (*OUTBOUND_KINDS, since_iso),
            ).fetchall()
        else:
            cols = ", ".join(f"a.{c.strip()}" for c in _COLUMNS.split(", "))
            rows = self.conn.execute(
                f"SELECT {cols} FROM actions a JOIN tasks t ON t.id = a.task_id"
                f" WHERE a.kind IN ({placeholders}) AND a.sent_at >= ? AND t.drawer = ?"
                " ORDER BY a.sent_at DESC, a.id DESC",
                (*OUTBOUND_KINDS, since_iso, drawer),
            ).fetchall()
        return [_action(row) for row in rows]

    def content_of(self, action_id: int) -> dict[str, Any]:
        return self.get(action_id).get("content") or {}

    def unsettled(self, task_id: str, kinds: tuple[str, ...] = STAGE2_KINDS) -> list[dict[str, Any]]:
        if not kinds:
            return []
        placeholders = ",".join("?" for _ in kinds)
        rows = self.conn.execute(
            f"SELECT {_COLUMNS} FROM actions"
            f" WHERE task_id=? AND kind IN ({placeholders}) AND status IN ('prepared','approved','sent') ORDER BY id",
            (task_id, *kinds),
        ).fetchall()
        return [_action(row) for row in rows]

    def by_status(self, kinds: tuple[str, ...], statuses: tuple[str, ...]) -> list[dict[str, Any]]:
        if not kinds or not statuses:
            return []
        k_ph = ",".join("?" for _ in kinds)
        s_ph = ",".join("?" for _ in statuses)
        rows = self.conn.execute(
            f"SELECT {_COLUMNS} FROM actions WHERE kind IN ({k_ph}) AND status IN ({s_ph}) ORDER BY id",
            (*kinds, *statuses),
        ).fetchall()
        return [_action(row) for row in rows]
