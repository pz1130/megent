"""Outbound action ledger query view for weekly command summaries and Client API details."""
from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from megent.harness.actions import OUTBOUND_KINDS, ActionLedger
from megent.i18n import t

DONE_OUTBOUND_STATUSES: tuple[str, ...] = ("ok", "unknown", "failed", "self_done", "remedied")


def _local_stamp(iso_str: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone().strftime("%m-%d %H:%M")
    except ValueError:
        return iso_str[:16]


def summarize_outbound(kind: str, account: str, content: dict[str, Any], target: dict[str, Any]) -> str:
    """Format an outbound action summary in the active interface language."""
    if kind == "mail_send":
        subject = str(content.get("subject") or target.get("subject") or "")
        to_list = content.get("to") or target.get("to") or ()
        return t("ledger.what.mail_send", subject=subject, to=", ".join(str(x) for x in to_list))
    if kind == "mail_trash":
        n = len(content.get("items") or target.get("seqs") or ())
        return t("ledger.what.mail_trash", n=n)
    if kind == "connector_call":
        title = str(content.get("title") or target.get("title") or account or "")
        fn = str(content.get("function") or target.get("function") or "")
        return t("ledger.what.connector_call", title=title, function=fn)
    if kind == "file_write":
        items = content.get("items") or target.get("items") or ()
        names = ", ".join(Path(str(it.get("to") or "")).name for it in items)
        return t("ledger.what.file_write", n=len(items), names=names)
    if kind in ("computer_act", "computer_upload"):
        app = content.get("app_name") or target.get("app", "")
        if kind == "computer_act":
            return t("ledger.kind.computer_act", app=app, label=content.get("label") or target.get("label", ""))
        return t("ledger.kind.computer_upload", app=app, file=content.get("name") or target.get("file", ""))
    return kind


class LedgerView:
    """Read-only queries over completed/settled outbound actions and their approval trails."""

    def __init__(self, conn, ledger: ActionLedger, clock=time.time) -> None:
        self.conn = conn
        self.ledger = ledger
        self.clock = clock

    def list(self, since_iso: str, drawer: str | None, limit: int = 100) -> list[dict[str, Any]]:
        k_ph = ",".join("?" for _ in OUTBOUND_KINDS)
        s_ph = ",".join("?" for _ in DONE_OUTBOUND_STATUSES)
        params: list[Any] = [*OUTBOUND_KINDS, *DONE_OUTBOUND_STATUSES, since_iso]
        drawer_clause = ""
        if drawer is not None:
            drawer_clause = " AND t.drawer = ?"
            params.append(drawer)
        params.append(limit)
        rows = self.conn.execute(
            "SELECT a.id, a.kind, a.task_id, t.drawer, a.status, COALESCE(a.sent_at, a.updated_at),"
            " a.account, a.content, a.target, a.card_id"
            " FROM actions a LEFT JOIN tasks t ON t.id = a.task_id"
            f" WHERE a.kind IN ({k_ph}) AND a.status IN ({s_ph})"
            f"   AND COALESCE(a.sent_at, a.updated_at) >= ?{drawer_clause}"
            " ORDER BY COALESCE(a.sent_at, a.updated_at) DESC, a.id DESC LIMIT ?",
            tuple(params),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for aid, kind, task_id, t_drawer, status, at, account, content_raw, target_raw, card_id in rows:
            content = json.loads(content_raw) if content_raw else {}
            target = json.loads(target_raw) if target_raw else {}
            cid = card_id
            if cid is None:
                ap = self.conn.execute(
                    "SELECT card_id FROM approvals WHERE action_id=? ORDER BY id DESC LIMIT 1",
                    (aid,),
                ).fetchone()
                if ap is not None:
                    cid = ap[0]
            out.append({
                "id": int(aid),
                "kind": kind,
                "task_id": task_id,
                "drawer": t_drawer,
                "status": status,
                "at": at,
                "summary": summarize_outbound(kind, account, content, target),
                "card_id": cid,
            })
        return out

    def detail(self, action_id: int) -> dict[str, Any]:
        action = self.ledger.get(action_id)
        t_row = self.conn.execute("SELECT drawer FROM tasks WHERE id=?", (action["task_id"],)).fetchone()
        drawer = t_row[0] if t_row is not None else None
        ap_rows = self.conn.execute(
            "SELECT card_id, status, decided_via, approved_at, void_reason"
            " FROM approvals WHERE action_id=? ORDER BY id DESC",
            (action_id,),
        ).fetchall()
        approvals = [
            {
                "card_id": r[0],
                "status": r[1],
                "decided_via": r[2],
                "approved_at": r[3],
                "void_reason": r[4],
            }
            for r in ap_rows
        ]
        card_id = action.get("card_id") or (approvals[0]["card_id"] if approvals else None)
        content = action.get("content") or {}
        return {
            "id": int(action["id"]),
            "kind": action["kind"],
            "task_id": action["task_id"],
            "drawer": drawer,
            "status": action["status"],
            "at": action.get("sent_at") or action.get("updated_at"),
            "summary": summarize_outbound(action["kind"], action["account"], content, action.get("target") or {}),
            "card_id": card_id,
            "content": content,
            "approvals": approvals,
            "receipt": action.get("receipt"),
        }

    def week_parts(self, drawer: str | None = None) -> list[dict[str, Any]]:
        local_now = datetime.fromtimestamp(self.clock()).astimezone()
        monday_local = local_now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=local_now.weekday())
        since_utc = monday_local.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        rows = self.list(since_utc, drawer, limit=100)
        if not rows:
            return [{"text_key": "ledger.empty", "params": {}}]
        parts: list[dict[str, Any]] = [
            {"text_key": "ledger.week_title", "params": {"since": monday_local.strftime("%m-%d")}}
        ]
        for row in rows:
            status_label = t(f"ledger.status.{row['status']}")
            parts.append({
                "text_key": "ledger.line",
                "params": {"at": _local_stamp(str(row["at"])), "what": row["summary"], "status": status_label},
            })
        return parts
