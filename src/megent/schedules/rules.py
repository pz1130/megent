"""Supported wall-clock recurrence rules for scheduled work."""
from __future__ import annotations

import os
from datetime import datetime, time, timedelta, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from jsonschema import Draft202012Validator

from megent.i18n import fmt_date, t


_TIME = {"type": "string", "pattern": r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"}
_AT = {"type": "string", "pattern": r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T" + _TIME["pattern"][1:]}
_DAYS = {"type": "array", "minItems": 1, "maxItems": 7, "uniqueItems": True,
         "items": {"type": "integer", "minimum": 0, "maximum": 6}}
_DAY = {"type": "integer", "minimum": 1, "maximum": 28}


def _variant(kind: str, **fields) -> dict:
    return {"type": "object", "required": ["type", *fields], "additionalProperties": False,
            "properties": {"type": {"const": kind}, **fields}}


RULE_SCHEMA = {"oneOf": [
    _variant("once", at=_AT),
    _variant("daily", time=_TIME),
    _variant("weekdays", time=_TIME),
    _variant("weekly", days=_DAYS, time=_TIME),
    _variant("monthly", day=_DAY, time=_TIME),
]}
_validator = Draft202012Validator(RULE_SCHEMA)


def local_tz() -> tzinfo:
    """Use the Mac's named time zone so future occurrences follow daylight-saving changes."""
    name = os.getenv("TZ", "").removeprefix(":")
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    try:
        localtime = Path("/etc/localtime")
        resolved = str(localtime.resolve())
        if "/zoneinfo/" in resolved:
            return ZoneInfo(resolved.split("/zoneinfo/", 1)[1])
        with localtime.open("rb") as source:
            return ZoneInfo.from_file(source)
    except (OSError, ZoneInfoNotFoundError, ValueError):
        return datetime.now().astimezone().tzinfo


def _wall_time(candidate: datetime, after: datetime) -> datetime:
    wall = candidate.replace(tzinfo=after.tzinfo, fold=0)
    if wall.tzinfo is None:
        return wall
    # On a spring-forward day, move nonexistent local times forward by the clock change.
    return datetime.fromtimestamp(wall.timestamp(), after.tzinfo)


def next_due(rule: dict, after: datetime) -> datetime | None:
    """Return the first occurrence strictly after the supplied time."""
    kind = rule["type"]
    after_ts = after.timestamp()
    if kind == "once":
        due = _wall_time(datetime.fromisoformat(rule["at"]), after)
        return due if due.timestamp() > after_ts else None

    at = time.fromisoformat(rule["time"])
    if kind == "monthly":
        day_of_month = int(rule["day"])
        day = after.date().replace(day=day_of_month)
        due = _wall_time(datetime.combine(day, at), after)
        if due.timestamp() <= after_ts:
            day = (day.replace(day=28) + timedelta(days=4)).replace(day=day_of_month)
            due = _wall_time(datetime.combine(day, at), after)
        return due

    days = rule["days"] if kind == "weekly" else range(5 if kind == "weekdays" else 7)
    for offset in range(8):
        day = after.date() + timedelta(days=offset)
        if day.weekday() in days:
            due = _wall_time(datetime.combine(day, at), after)
            if due.timestamp() > after_ts:
                return due
    raise ValueError("recurrence contains no valid weekday")


def future_rule(rule: dict, after: datetime) -> bool:
    if not _validator.is_valid(rule):
        return False
    try:
        return next_due(rule, after) is not None
    except (ValueError, OverflowError, OSError):
        return False


def runs_in(rule: dict, start: datetime, days: int) -> int:
    end = (start + timedelta(days=days)).timestamp()
    count = 0
    due = next_due(rule, start)
    while due is not None and due.timestamp() <= end:
        count += 1
        due = next_due(rule, due)
    return count


def describe(rule: dict) -> str:
    kind = rule["type"]
    if kind == "once":
        due = datetime.fromisoformat(rule["at"])
        return t("schedule.when.once", date=fmt_date(due), time=due.strftime("%H:%M"))
    parts = {"time": rule["time"]}
    if kind == "weekly":
        parts["days"] = t("schedule.weekday_separator").join(t(f"weekday.{d}") for d in sorted(rule["days"]))
    if kind == "monthly":
        parts["day"] = rule["day"]
    return t(f"schedule.when.{kind}", **parts)
