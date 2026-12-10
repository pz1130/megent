"""Delay notifications from scheduled runs during the user's quiet hours."""
from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

from megent.harness.limits import SCHEDULED_PROGRESS_DELAY_S
from megent.schedules.rules import local_tz
from megent.tasks.store import Origin


def quiet_end(settings, now: datetime) -> datetime | None:
    zone = local_tz()
    now = now.astimezone(zone)
    hours = settings.get("quiet.hours")
    start, end = (time.fromisoformat(hours[key]) for key in ("start", "end"))
    current = now.time()
    day = now.date()
    if start > end:
        if current >= start:
            day += timedelta(days=1)
        elif current >= end:
            return None
    elif not start <= current < end:
        return None
    return datetime.combine(day, end, tzinfo=zone)


def hold_for(conn, settings, task_id: str | None, purpose: str | None, now: float,
             schedule_id: str | None = None) -> float | None:
    if schedule_id is None and purpose != "weekly" and not conn.execute(
        "SELECT 1 FROM tasks WHERE id=? AND origin=?", (task_id, Origin.SCHEDULED),
    ).fetchone():
        return None
    end = quiet_end(settings, datetime.fromtimestamp(now, tz=UTC))
    until = end.timestamp() if end is not None else None
    if purpose == "progress":
        return max(now + SCHEDULED_PROGRESS_DELAY_S, until if until is not None else now)
    return until
