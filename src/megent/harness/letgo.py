"""Let-go autonomy suggestions (3 clean runs in a row for a scene) and instant revocation."""
from __future__ import annotations

import json
import logging
import secrets
import time
from datetime import UTC, datetime
from typing import Any

from megent.cards import Card, CardOption, CardService, new_card_id
from megent.db import transaction
from megent.habits.scene import norm_purpose
from megent.harness.limits import LETGO_STREAK
from megent.i18n import t
from megent.outbox import OutgoingKind

log = logging.getLogger("megent.harness.letgo")


def scene_of(profile: dict[str, Any]) -> tuple[str, str, str, str]:
    """Return canonical `(task_type, audience, purpose, language)` tuple for a task profile."""
    task_type = str(profile.get("task_type") or "other")
    audience = str(profile.get("recipient_category") or profile.get("recipient") or "")
    purpose = norm_purpose(profile.get("purpose"))
    language = str(profile.get("language") or "")
    return (task_type, audience, purpose, language)


def format_scene(scene: tuple[str, str, str, str]) -> str:
    """Format a scene tuple into a compact display label."""
    return " / ".join(part for part in scene if part)


def _letgo_options() -> list[CardOption]:
    return [
        CardOption("accept", label_key="letgo.option.accept"),
        CardOption("later", label_key="letgo.option.later"),
        CardOption("never", label_key="letgo.option.never"),
    ]


class LetGo:
    """Tracks clean execution streaks per scene and manages let-go cards and revocations."""

    def __init__(self, conn, tasks, profiler, cards: CardService, notifier, approvals, clock=time.time) -> None:
        self._conn = conn
        self._tasks = tasks
        self._profiler = profiler
        self._cards = cards
        self._notifier = notifier
        self._approvals = approvals
        self._clock = clock
        self._last_ts = 0.0

    def _next_stamp(self) -> str:
        ts = max(float(self._clock()), self._last_ts + 1e-6)
        self._last_ts = ts
        return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"

    def register(self, cards: CardService) -> None:
        """Bind answer handlers for `letgo` cards."""
        def in_txn(card: Card, option_id: str) -> list[int]:
            lg_id = card.data.get("letgo_id")
            if not lg_id:
                return []
            ts = self._next_stamp()
            if option_id == "accept":
                self._conn.execute(
                    "UPDATE letgo SET status='active', decided_at=? WHERE id=? AND status='proposed'",
                    (ts, lg_id),
                )
            elif option_id == "later":
                self._conn.execute(
                    "UPDATE letgo SET status='declined', decided_at=? WHERE id=? AND status='proposed'",
                    (ts, lg_id),
                )
            elif option_id == "never":
                self._conn.execute(
                    "UPDATE letgo SET status='never', decided_at=? WHERE id=? AND status='proposed'",
                    (ts, lg_id),
                )
            return []

        async def after(card: Card, option_id: str) -> None:
            await self._cards.push("home.changed", {})

        cards.on_answer("letgo", in_txn, after)

    async def _profile_for(self, task_id: str) -> dict[str, Any] | None:
        prof = self._profiler.get(task_id)
        if prof is not None:
            return prof
        return await self._profiler.ensure_id(task_id)

    def _drawer_for(self, task_id: str) -> str | None:
        task = self._tasks.get(task_id)
        drawer = task.drawer.value if hasattr(task.drawer, "value") else str(task.drawer)
        return drawer if drawer in ("work", "personal") else None

    def _has_active(self, drawer: str, scene: tuple[str, str, str, str]) -> bool:
        return (
            self._conn.execute(
                "SELECT 1 FROM letgo"
                " WHERE drawer=? AND task_type=? AND audience=? AND purpose=? AND language=? AND status='active'"
                " LIMIT 1",
                (drawer, *scene),
            ).fetchone()
            is not None
        )

    def is_let_go_sync(self, task_id: str) -> bool:
        """Check whether the task's scene is let-go using only an already-computed profile."""
        prof = self._profiler.get(task_id)
        drawer = self._drawer_for(task_id)
        if prof is None or drawer is None:
            return False
        return self._has_active(drawer, scene_of(prof))

    async def is_let_go(self, task_id: str) -> bool:
        """Check whether the task's scene is let-go, profiling on demand if absent."""
        drawer = self._drawer_for(task_id)
        if drawer is None:
            return False
        prof = await self._profile_for(task_id)
        if prof is None:
            return False
        return self._has_active(drawer, scene_of(prof))

    async def record(self, task_id: str, clean: bool, source: str, excerpt: str | None = None) -> str | None:
        """Record a task outcome signal; offer a let-go card after LETGO_STREAK consecutive clean runs."""
        drawer = self._drawer_for(task_id)
        if drawer is None:
            return None
        prof = await self._profile_for(task_id)
        if prof is None:
            return None
        scene = scene_of(prof)
        scene_json = json.dumps(list(scene), ensure_ascii=False)
        excerpt_clean = (excerpt or "")[:80].strip()
        created_cid: str | None = None
        created_oid: int | None = None

        with transaction(self._conn):
            at = self._next_stamp()
            self._conn.execute(
                "INSERT INTO letgo_signals (task_id, drawer, scene, clean, source, excerpt, at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(task_id) DO UPDATE SET"
                "   clean = MIN(letgo_signals.clean, excluded.clean),"
                "   source = CASE WHEN excluded.clean = 0 THEN excluded.source ELSE letgo_signals.source END,"
                "   excerpt = CASE WHEN excluded.excerpt != '' THEN excluded.excerpt ELSE letgo_signals.excerpt END",
                (task_id, drawer, scene_json, 1 if clean else 0, source, excerpt_clean, at),
            )
            if not clean:
                return None

            existing = self._conn.execute(
                "SELECT 1 FROM letgo"
                " WHERE drawer=? AND task_type=? AND audience=? AND purpose=? AND language=?"
                "   AND status IN ('proposed', 'active', 'never') LIMIT 1",
                (drawer, *scene),
            ).fetchone()
            if existing is not None:
                return None

            cutoff_row = self._conn.execute(
                "SELECT MAX(COALESCE(revoked_at, decided_at)) FROM letgo"
                " WHERE drawer=? AND task_type=? AND audience=? AND purpose=? AND language=?"
                "   AND status IN ('declined', 'revoked')",
                (drawer, *scene),
            ).fetchone()
            cutoff = cutoff_row[0] if cutoff_row is not None else None

            if cutoff is not None:
                rows = self._conn.execute(
                    "SELECT task_id, clean, source, excerpt FROM letgo_signals"
                    " WHERE drawer=? AND scene=? AND at > ? ORDER BY at DESC LIMIT ?",
                    (drawer, scene_json, cutoff, LETGO_STREAK),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT task_id, clean, source, excerpt FROM letgo_signals"
                    " WHERE drawer=? AND scene=? ORDER BY at DESC LIMIT ?",
                    (drawer, scene_json, LETGO_STREAK),
                ).fetchall()

            if len(rows) < LETGO_STREAK or not all(int(r[1]) == 1 for r in rows):
                return None

            chronological = list(reversed(rows))
            samples: list[dict[str, str]] = []
            sample_lines: list[str] = []
            has_approval = False
            for r_tid, _, r_source, r_excerpt in chronological:
                if r_source == "approval":
                    has_approval = True
                try:
                    title = self._tasks.get(r_tid).title
                except Exception:
                    t_row = self._conn.execute("SELECT title FROM tasks WHERE id=?", (r_tid,)).fetchone()
                    title = t_row[0] if t_row is not None else r_tid
                ex = str(r_excerpt or "")
                samples.append({"task_id": r_tid, "title": title, "excerpt": ex})
                sample_lines.append(f"· {title}：{ex}" if ex else f"· {title}")

            lg_id = "lg_" + secrets.token_hex(4)
            cid = new_card_id()
            tier_note = t("letgo.tier2_note") if has_approval else ""
            prompt = {
                "text_key": "letgo.card",
                "params": {
                    "n": LETGO_STREAK,
                    "scene": format_scene(scene),
                    "samples": "\n".join(sample_lines),
                    "tier_note": tier_note,
                },
            }
            self._conn.execute(
                "INSERT INTO letgo"
                " (id, drawer, task_type, audience, purpose, language, status, card_id, samples, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, 'proposed', ?, ?, ?)",
                (lg_id, drawer, *scene, cid, json.dumps(samples, ensure_ascii=False), self._next_stamp()),
            )
            _, created_oid = self._cards.create_in_txn(
                None,
                "letgo",
                prompt,
                _letgo_options(),
                data={"drawer": drawer, "letgo_id": lg_id},
                card_id=cid,
            )
            created_cid = cid

        if created_oid is not None:
            await self._notifier.announce(created_oid)
            await self._cards.push("home.changed", {})
        return created_cid

    async def record_approval(self, task_id: str, clean: bool, excerpt: str | None = None) -> None:
        """Convenience wrapper for outbound approval outcome signals."""
        await self.record(task_id, clean, "approval", excerpt=excerpt)

    def revoke(self, letgo_id: str) -> bool:
        """Revoke an active let-go entry and bump approval.epoch so open approvals void."""
        with transaction(self._conn):
            cur = self._conn.execute(
                "UPDATE letgo SET status='revoked', revoked_at=? WHERE id=? AND status='active'",
                (self._next_stamp(), letgo_id),
            )
            if cur.rowcount != 1:
                return False
            self._approvals.bump_epoch_in_txn()
            return True

    async def revoke_for_task(self, task_id: str) -> str:
        """Revoke active let-go matching `task_id`'s drawer and scene, returning i18n status key."""
        drawer = self._drawer_for(task_id)
        if drawer is None:
            return "letgo.none"
        prof = await self._profile_for(task_id)
        if prof is None:
            return "letgo.none"
        scene = scene_of(prof)
        row = self._conn.execute(
            "SELECT id FROM letgo"
            " WHERE drawer=? AND task_type=? AND audience=? AND purpose=? AND language=? AND status='active'"
            " LIMIT 1",
            (drawer, *scene),
        ).fetchone()
        if row is None:
            return "letgo.none"
        return "letgo.revoked" if self.revoke(row[0]) else "letgo.none"

    async def scene_label_for_task(self, task_id: str) -> str:
        prof = await self._profile_for(task_id)
        return format_scene(scene_of(prof)) if prof is not None else ""

    def list(self, drawer: str | None = None) -> list[dict[str, Any]]:
        """List let-go entries (all statuses or filtered by drawer) for Client API."""
        sql = (
            "SELECT id, drawer, task_type, audience, purpose, language, status, card_id, samples, created_at, decided_at, revoked_at"
            " FROM letgo"
        )
        args: tuple[Any, ...] = ()
        if drawer is not None:
            sql += " WHERE drawer=?"
            args = (drawer,)
        sql += " ORDER BY created_at DESC, rowid DESC"
        out: list[dict[str, Any]] = []
        for row in self._conn.execute(sql, args).fetchall():
            scene = (row[2], row[3], row[4], row[5])
            out.append({
                "id": row[0],
                "drawer": row[1],
                "task_type": row[2],
                "audience": row[3],
                "purpose": row[4],
                "language": row[5],
                "scene": format_scene(scene),
                "status": row[6],
                "card_id": row[7],
                "samples": json.loads(row[8]),
                "created_at": row[9],
                "decided_at": row[10],
                "revoked_at": row[11],
            })
        return out
