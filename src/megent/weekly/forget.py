"""Weekly tidy/reflect/letgo copy scrubbing for the forget pipeline."""
from __future__ import annotations

import sqlite3
from collections.abc import Callable

from megent.cards import CardService
from megent.db import now_iso


def _like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class WeeklyForget:
    """Removes copies of forgotten records/entries from Stage 3 tables inside the forget transaction."""

    def __init__(self, conn: sqlite3.Connection, cards: CardService | None = None) -> None:
        self._conn = conn
        self._cards = cards
        self._voided: list[str] = []

    def voided_cards(self) -> list[str]:
        out = list(self._voided)
        self._voided.clear()
        return out

    def _void_real_cards(self, card_ids: list[str]) -> None:
        if not card_ids:
            return
        if self._cards is not None:
            voided = self._cards.void_ids_in_txn(card_ids)
        else:
            ph = ",".join("?" * len(card_ids))
            voided = [
                r[0]
                for r in self._conn.execute(
                    f"SELECT id FROM cards WHERE status='open' AND id IN ({ph})",
                    card_ids,
                ).fetchall()
            ]
            if voided:
                vph = ",".join("?" * len(voided))
                self._conn.execute(f"UPDATE cards SET status='void' WHERE id IN ({vph})", voided)
        for cid in voided:
            if cid not in self._voided:
                self._voided.append(cid)

    def _void_weekly_cards(self, rows: list[tuple[int, str | None]]) -> None:
        if not rows:
            return
        wids = [wid for wid, _ in rows]
        cids = [cid for _, cid in rows if cid]
        ph = ",".join("?" * len(wids))
        self._conn.execute(
            f"UPDATE weekly_cards SET status='void', data='{{}}', decided_at=? WHERE id IN ({ph})",
            (now_iso(), *wids),
        )
        self._void_real_cards(cids)

    def on_record_dropped(self, record_id: str) -> None:
        pat = f'%"{_like_escape(record_id)}"%'
        self._conn.execute(
            "DELETE FROM tidy_changes "
            "WHERE target=? OR before LIKE ? ESCAPE '\\' OR after LIKE ? ESCAPE '\\'",
            (record_id, pat, pat),
        )
        self._conn.execute(
            "DELETE FROM reflect_evidence WHERE ref=? OR json_extract(detail, '$.record_id')=?",
            (f"record:{record_id}", record_id),
        )
        rows = self._conn.execute(
            "SELECT id, card_id FROM weekly_cards "
            "WHERE status IN ('queued', 'shown') "
            "  AND (json_extract(data, '$.record_id')=? "
            "       OR EXISTS (SELECT 1 FROM json_each(data, '$.record_ids') WHERE value=?) "
            "       OR EXISTS (SELECT 1 FROM json_each(data, '$.targets') WHERE json_extract(value, '$.record_id')=?))",
            (record_id, record_id, record_id),
        ).fetchall()
        self._void_weekly_cards([(int(r[0]), r[1]) for r in rows])

    def on_entries_dropped(self, entry_ids: list[int]) -> None:
        if not entry_ids:
            return
        ids = [int(eid) for eid in entry_ids]
        ph = ",".join("?" * len(ids))
        self._conn.execute(
            f"DELETE FROM tidy_changes WHERE EXISTS (SELECT 1 FROM json_each(basis) WHERE value IN ({ph}))",
            ids,
        )
        refs = [f"entry:{eid}" for eid in ids]
        rph = ",".join("?" * len(refs))
        self._conn.execute(f"DELETE FROM reflect_evidence WHERE ref IN ({rph})", refs)

        wrows = self._conn.execute(
            f"SELECT id, card_id FROM weekly_cards "
            f"WHERE status IN ('queued', 'shown') "
            f"  AND EXISTS (SELECT 1 FROM json_each(data, '$.examples') WHERE value IN ({rph}))",
            refs,
        ).fetchall()
        self._void_weekly_cards([(int(r[0]), r[1]) for r in wrows])

        task_ids = [
            r[0]
            for r in self._conn.execute(
                f"SELECT DISTINCT t.id FROM tasks t JOIN entries e ON e.session_id=t.session_id "
                f"WHERE e.id IN ({ph})",
                ids,
            ).fetchall()
        ]
        if task_ids:
            tph = ",".join("?" * len(task_ids))
            lrows = self._conn.execute(
                f"SELECT id, card_id FROM letgo "
                f"WHERE status='proposed' "
                f"  AND EXISTS (SELECT 1 FROM json_each(samples) WHERE json_extract(value, '$.task_id') IN ({tph}))",
                task_ids,
            ).fetchall()
            if lrows:
                lids = [r[0] for r in lrows]
                cids = [r[1] for r in lrows if r[1]]
                self._void_real_cards(cids)
                lph = ",".join("?" * len(lids))
                self._conn.execute(f"DELETE FROM letgo WHERE id IN ({lph})", lids)

    def on_any_drop(self) -> None:
        self._conn.execute(
            "DELETE FROM reflect_evidence "
            "WHERE ref LIKE 'draft:%' "
            "  AND NOT EXISTS (SELECT 1 FROM drafts_out WHERE id = CAST(substr(reflect_evidence.ref, 7) AS INTEGER))"
        )
        self._conn.execute(
            "DELETE FROM tidy_changes "
            "WHERE target LIKE 'n\\_%' ESCAPE '\\' "
            "  AND NOT EXISTS (SELECT 1 FROM work_notes WHERE id = tidy_changes.target AND status <> 'deleted')"
        )


def weekly_drops(
    conn: sqlite3.Connection, paths
) -> tuple[list[Callable[[list[int]], None]], list[Callable[[], None]], list[Callable[[str], None]]]:
    """Return `(entry_drops, any_drops, record_drops)` for offline restore / replay."""
    _ = paths
    wf = WeeklyForget(conn, None)
    return [wf.on_entries_dropped], [wf.on_any_drop], [wf.on_record_dropped]
