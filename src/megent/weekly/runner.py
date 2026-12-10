"""Weekly runner scheduling work-then-personal tidy, reflect, and summary delivery."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from megent.db import transaction
from megent.harness.limits import WEEKLY_CHECK_EVERY_S
from megent.harness.turns import Parked
from megent.logs import log_event
from megent.models.background import BadModelOutput
from megent.models.gateway import ModelFatal, ModelUnavailable

log = logging.getLogger("megent.weekly.runner")
_DRAWERS: tuple[str, ...] = ("work", "personal")
_RETRYABLE_MODEL_ERRORS = (Parked, ModelUnavailable, ModelFatal, BadModelOutput)


def _default_tz():
    return datetime.now().astimezone().tzinfo or UTC


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def iso_week(ts: float, tz=None) -> str:
    """Return ISO year-week label (e.g. '2026-W47') in the target timezone."""
    dt = datetime.fromtimestamp(ts, tz or _default_tz())
    cal = dt.isocalendar()
    return f"{cal.year}-W{cal.week:02d}"


def week_start(ts: float, tz=None) -> float:
    """Return local Monday 00:00:00 Unix timestamp for the week containing `ts`."""
    tzi = tz or _default_tz()
    dt = datetime.fromtimestamp(ts, tzi)
    monday = dt.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=dt.weekday())
    return monday.timestamp()


def due_at(ts: float, tz, at: dict[str, Any]) -> float:
    """Return the Unix timestamp when the weekly job becomes due for the week of `ts`."""
    tzi = tz or _default_tz()
    monday_dt = datetime.fromtimestamp(week_start(ts, tzi), tzi)
    weekday = int(at["weekday"])
    hh, mm = (int(x) for x in str(at["time"]).split(":"))
    target_date = (monday_dt + timedelta(days=weekday)).date()
    return datetime(target_date.year, target_date.month, target_date.day, hh, mm, tzinfo=tzi).timestamp()


class WeeklyRunner:
    """Orchestrates weekly tidy -> reflect -> summary per drawer cleanly and resumably."""

    def __init__(self, conn, settings, tidy, reflect, summary, clock=time.time, tz=None) -> None:
        self._conn = conn
        self._settings = settings
        self._tidy = tidy
        self._reflect = reflect
        self._summary = summary
        self._clock = clock
        self._tz = tz if tz is not None else _default_tz()

    async def run_once(self) -> list[str]:
        """Run any drawer whose weekly job is due and not yet done for the current ISO week."""
        if self._settings.get("system.paused_all"):
            return []
        now = float(self._clock())
        at_cfg = self._settings.get("weekly.at") or {"weekday": 6, "time": "20:00"}
        if now < due_at(now, self._tz, at_cfg):
            return []

        week = iso_week(now, self._tz)
        ran_drawers: list[str] = []

        for drawer in _DRAWERS:
            if self._settings.get("system.paused_all"):
                break
            row = self._conn.execute(
                "SELECT id, status, tidy_done, reflect_done, summary_outgoing, counts"
                " FROM weekly_runs WHERE drawer=? AND week=?",
                (drawer, week),
            ).fetchone()
            if row is not None and row[1] == "done":
                continue

            now_iso_str = _iso(self._clock())
            if row is None:
                prev = self._conn.execute(
                    "SELECT until_at FROM weekly_runs WHERE drawer=? AND status='done'"
                    " ORDER BY until_at DESC, id DESC LIMIT 1",
                    (drawer,),
                ).fetchone()
                since_at = prev[0] if prev is not None else _iso(now - 7 * 86400)
                until_at = _iso(now)
                with transaction(self._conn):
                    cur = self._conn.execute(
                        "INSERT INTO weekly_runs"
                        " (drawer, week, status, tidy_done, reflect_done, since_at, until_at, started_at)"
                        " VALUES (?, ?, 'running', 0, 0, ?, ?, ?)",
                        (drawer, week, since_at, until_at, now_iso_str),
                    )
                    run_id = int(cur.lastrowid)
                tidy_done, reflect_done, summary_outgoing = False, False, None
                counts: dict[str, int] = {}
            else:
                run_id = int(row[0])
                tidy_done = bool(row[2])
                reflect_done = bool(row[3])
                summary_outgoing = row[4]
                counts = json.loads(row[5]) if row[5] else {}
                with transaction(self._conn):
                    self._conn.execute("UPDATE weekly_runs SET status='running' WHERE id=?", (run_id,))

            try:
                if not tidy_done:
                    counts = await self._tidy.run(run_id, drawer)
                    with transaction(self._conn):
                        self._conn.execute(
                            "UPDATE weekly_runs SET tidy_done=1, counts=? WHERE id=?",
                            (json.dumps(counts, ensure_ascii=False), run_id),
                        )
                if not reflect_done:
                    await self._reflect.run(run_id, drawer)
                    with transaction(self._conn):
                        self._conn.execute("UPDATE weekly_runs SET reflect_done=1 WHERE id=?", (run_id,))
                if summary_outgoing is None:
                    outgoing_id = await self._summary.send(run_id, drawer, counts)
                else:
                    outgoing_id = summary_outgoing
                with transaction(self._conn):
                    self._conn.execute(
                        "UPDATE weekly_runs SET status='done', summary_outgoing=?, finished_at=? WHERE id=?",
                        (outgoing_id, _iso(self._clock()), run_id),
                    )
                ran_drawers.append(drawer)
            except _RETRYABLE_MODEL_ERRORS as exc:
                log_event(log, "weekly.drawer_failed", drawer=drawer, week=week, error_type=type(exc).__name__)
                with transaction(self._conn):
                    self._conn.execute("UPDATE weekly_runs SET status='failed' WHERE id=?", (run_id,))

        return ran_drawers

    async def run_forever(self, stop: asyncio.Event) -> None:
        """Poll periodically on WEEKLY_CHECK_EVERY_S until `stop` is set."""
        while not stop.is_set():
            try:
                await self.run_once()
            except Exception as exc:
                log_event(log, "weekly.loop_error", error_type=type(exc).__name__)
            try:
                await asyncio.wait_for(stop.wait(), timeout=WEEKLY_CHECK_EVERY_S)
            except TimeoutError:
                continue
