"""Weekly proposal card queue helpers and dedup guards."""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections.abc import Sequence

from megent.db import now_iso, transaction
from megent.logs import log_event

log = logging.getLogger("megent.weekly.cards")


def card_fingerprint(raw: str) -> str:
    """Return the canonical 16-hex-char fingerprint for a weekly card."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def queue_card(
    conn: sqlite3.Connection,
    drawer: str,
    source: str,
    kind: str,
    fingerprint: str,
    evidence: int,
    data: dict,
    record_ids: Sequence[str] = (),
    expected: dict[str, int] | None = None,
) -> bool:
    """Enqueue a weekly card in `weekly_cards` after dedup, ask-list, and version checks."""
    with transaction(conn):
        if conn.execute(
            "SELECT 1 FROM weekly_declined WHERE drawer=? AND source=? AND fingerprint=?",
            (drawer, source, fingerprint),
        ).fetchone():
            return False
        if conn.execute(
            "SELECT 1 FROM weekly_cards WHERE drawer=? AND source=? AND fingerprint=? AND status IN ('queued', 'shown')",
            (drawer, source, fingerprint),
        ).fetchone():
            return False

        extra_ids: list[str] = []
        if isinstance(data.get("record_id"), str):
            extra_ids.append(data["record_id"])
        if isinstance(data.get("record_ids"), (list, tuple)):
            extra_ids.extend(r for r in data["record_ids"] if isinstance(r, str))
        check_ids = list(dict.fromkeys([*record_ids, *extra_ids]))
        if check_ids:
            ph = ",".join("?" * len(check_ids))
            open_ask = conn.execute(
                f"SELECT 1 FROM ask_items WHERE persona_id='pe_me' AND status IN ('open', 'asked', 'later') AND ("
                f"record_id IN ({ph}) OR EXISTS (SELECT 1 FROM json_each(related_ids) WHERE value IN ({ph}))) LIMIT 1",
                (*check_ids, *check_ids),
            ).fetchone()
            if open_ask:
                return False

        lookup_ids = list(dict.fromkeys([*record_ids, *(expected.keys() if expected else ())]))
        by_id: dict[str, tuple[int, str, str]] = {}
        if lookup_ids:
            ph = ",".join("?" * len(lookup_ids))
            for rid, ver, status, rec_drawer in conn.execute(
                f"SELECT id, version, status, drawer FROM memory_records WHERE id IN ({ph})",
                lookup_ids,
            ).fetchall():
                by_id[rid] = (int(ver), status, rec_drawer)
        for rid in lookup_ids:
            if rid not in by_id:
                log_event(log, "weekly.card_target_missing", kind=kind, reason="missing")
                return False
        if expected is not None:
            for rid, exp_ver in expected.items():
                if by_id[rid][0] != exp_ver:
                    log_event(log, "weekly.card_stale_skipped", kind=kind, reason="version_changed")
                    return False

        targets = [
            {
                "record_id": rid,
                "version": by_id[rid][0],
                "status": by_id[rid][1],
                "drawer": by_id[rid][2],
            }
            for rid in dict.fromkeys(record_ids)
        ]
        payload = dict(data)
        payload.setdefault("drawer", drawer)
        payload["targets"] = targets
        conn.execute(
            "INSERT INTO weekly_cards (drawer, source, fingerprint, kind, evidence, data, status, created_at) "
            "VALUES (?,?,?,?,?,?, 'queued', ?)",
            (drawer, source, fingerprint, kind, int(evidence), json.dumps(payload, ensure_ascii=False), now_iso()),
        )
        return True
