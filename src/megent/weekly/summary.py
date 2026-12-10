"""Weekly summary and capped weekly proposal card issuer."""
from __future__ import annotations

import json
import sqlite3

from megent.cards import CardOption, CardService
from megent.db import transaction
from megent.harness.limits import REFLECT_MAX_CARDS, TIDY_MAX_CARDS
from megent.harness.lists import NumberedLists
from megent.i18n import t
from megent.outbox import Notifier, OutgoingKind
from megent.weekly.changes import TidyChanges


def _build_card_spec(kind: str, wdata: dict) -> tuple[dict, list[CardOption], bool]:
    if kind == "still_doing":
        prompt = {"text_key": "weekly.card_still_doing", "params": {"project": wdata["project"], "days": wdata["days"]}}
        options = [CardOption("ended", label_key="weekly.option.ended"), CardOption("still", label_key="weekly.option.still")]
        return prompt, options, False
    if kind == "schedule_suggest":
        weekday_label = t(f"weekday.{wdata['weekday']}")
        prompt = {
            "text_key": "weekly.card_schedule",
            "params": {"n": wdata.get("streak", 3), "weekday": weekday_label, "what": wdata["what"]},
        }
        options = [CardOption("accept", label_key="weekly.option.accept"), CardOption("decline", label_key="weekly.option.decline")]
        return prompt, options, False
    examples = list(wdata.get("examples") or ())
    examples_str = ", ".join(examples) or "—"
    prompt = {
        "parts": [
            {
                "text_key": "weekly.card",
                "params": {
                    "finding": wdata.get("finding", ""),
                    "examples": examples_str,
                    "before": wdata.get("before") or "—",
                    "after": wdata.get("after", ""),
                },
            },
            {"text_key": "weekly.edit_hint", "params": {}},
        ],
        "examples": examples,
    }
    options = [CardOption("accept", label_key="weekly.option.accept"), CardOption("decline", label_key="weekly.option.decline")]
    return prompt, options, True


async def show_cards(
    conn: sqlite3.Connection,
    cards: CardService,
    notifier,
    run_id: int,
    drawer: str,
) -> list[str]:
    """Promote up to REFLECT_MAX_CARDS reflect cards and TIDY_MAX_CARDS tidy cards for `drawer` to open `weekly` cards."""
    created: list[tuple[str, int]] = []
    with transaction(conn):
        for source, cap in (("reflect", REFLECT_MAX_CARDS), ("tidy", TIDY_MAX_CARDS)):
            rows = conn.execute(
                "SELECT id, kind, data FROM weekly_cards "
                "WHERE drawer=? AND source=? AND status='queued' "
                "ORDER BY evidence DESC, id ASC LIMIT ?",
                (drawer, source, cap),
            ).fetchall()
            for wid, kind, data_json in rows:
                wdata = json.loads(data_json)
                prompt, options, free_text = _build_card_spec(kind, wdata)
                card_data = {**wdata, "drawer": drawer, "weekly_card_id": wid, "weekly_kind": kind, "free_text": free_text}
                cid, oid = cards.create_in_txn(None, "weekly", prompt, options, data=card_data, purpose="weekly")
                conn.execute("UPDATE weekly_cards SET status='shown', run_id=?, card_id=? WHERE id=?", (run_id, cid, wid))
                created.append((cid, oid))
    if notifier is not None:
        for _, oid in created:
            await notifier.announce(oid)
    if created:
        await cards.push("home.changed", {})
    return [cid for cid, _ in created]


class WeeklySummary:
    """Sends weekly summaries, details what was tidied, and handles numbered tidy undo."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        cards: CardService,
        notifier: Notifier,
        changes: TidyChanges,
    ) -> None:
        self._conn = conn
        self._cards = cards
        self._notifier = notifier
        self._changes = changes

    async def send(self, run_id: int, drawer: str, counts: dict | None = None) -> int | None:
        if counts is None:
            row = self._conn.execute("SELECT counts FROM weekly_runs WHERE id=?", (run_id,)).fetchone()
            counts = json.loads(row[0]) if (row and row[0]) else {"updated": 0, "merged": 0, "notes": 0, "refs": 0}
        has_queued = (
            self._conn.execute(
                "SELECT 1 FROM weekly_cards WHERE drawer=? AND status='queued' LIMIT 1",
                (drawer,),
            ).fetchone()
            is not None
        )
        updated = int(counts.get("updated", 0))
        merged = int(counts.get("merged", 0))
        notes = int(counts.get("notes", 0))
        refs = int(counts.get("refs", 0))
        if not has_queued and updated <= 0:
            return None

        parts: list[dict] = [{"text_key": "weekly.summary_title", "params": {"drawer": t(f"drawer.{drawer}")}}]
        if updated or merged or notes or refs:
            parts.append(
                {
                    "text_key": "weekly.tidy_line",
                    "params": {"updated": updated, "merged": merged, "notes": notes, "refs": refs},
                }
            )
        summary_oid = self._notifier.enqueue(None, OutgoingKind.TEXT, {"parts": parts}, purpose="weekly")
        await self._notifier.announce(summary_oid)
        await show_cards(self._conn, self._cards, self._notifier, run_id, drawer)
        return summary_oid

    def detail_parts(self, drawer: str | None = None) -> list[dict]:
        drawers = (drawer,) if drawer in ("work", "personal") else ("work", "personal")
        changes: list[dict] = []
        for d in drawers:
            rid = self._changes.latest_run(d)
            if rid is not None:
                changes.extend(self._changes.for_run(rid))
        if not changes:
            return [{"text_key": "weekly.tidy_nothing", "params": {}}]
        with transaction(self._conn):
            NumberedLists(self._conn).save("tidy", None, [f"tidy:{c['id']}" for c in changes])
        parts: list[dict] = [{"text_key": "weekly.tidy_detail_title", "params": {}}]
        for n, c in enumerate(changes, 1):
            parts.append(
                {
                    "text_key": "weekly.tidy_detail_line",
                    "params": {"n": n, "what": self._changes.describe(c)},
                }
            )
        return parts

    def undo_parts(self, n: int, drawer: str | None = None) -> list[dict]:
        _ = drawer
        raw = NumberedLists(self._conn).resolve("tidy", n)
        if raw is None or not raw.startswith("tidy:"):
            return [{"text_key": "memory.no_such_item", "params": {"n": str(n)}}]
        cid = int(raw.removeprefix("tidy:"))
        row = self._conn.execute(
            "SELECT id, run_id, kind, target, before, after, basis, undone_at, created_at "
            "FROM tidy_changes WHERE id=?",
            (cid,),
        ).fetchone()
        if row is None:
            return [{"text_key": "memory.no_such_item", "params": {"n": str(n)}}]
        change = {
            "id": row[0],
            "run_id": row[1],
            "kind": row[2],
            "target": row[3],
            "before": json.loads(row[4]),
            "after": json.loads(row[5]),
            "basis": json.loads(row[6]),
            "undone_at": row[7],
            "created_at": row[8],
        }
        desc = self._changes.describe(change)
        status = self._changes.undo(cid)
        if status == "undone":
            return [{"text_key": "weekly.undone", "params": {"what": desc}}]
        return [{"text_key": "weekly.undo_stale", "params": {"what": desc}}]
