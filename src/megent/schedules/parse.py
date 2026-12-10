"""Interpret scheduling requests without treating model-produced instructions as user input."""
from __future__ import annotations

import json
import logging
from datetime import datetime
from uuid import uuid4

from jsonschema import Draft202012Validator, ValidationError

from megent.harness.turns import Parked
from megent.logs import log_event
from megent.models.background import BadModelOutput
from megent.models.gateway import ModelFatal, ModelUnavailable
from megent.prompts.templates import load
from megent.schedules.rules import future_rule


log = logging.getLogger(__name__)
_FIELDS = {"kind": {"enum": ["task", "reminder"]}, "rule": {"type": "object"},
           "task_text": {"type": "string", "minLength": 1, "maxLength": 500}}
PARSE_SCHEMA = {"type": "object", "required": ["is_schedule"], "additionalProperties": False,
                "properties": {"is_schedule": {"type": "boolean"},
                               "drawer_hint": {"enum": ["work", "personal", None]}, **_FIELDS}}
EDIT_SCHEMA = {"type": "object", "required": ["understood"], "additionalProperties": False,
               "properties": {"understood": {"type": "boolean"}, **_FIELDS}}


async def _parse(bg, name: str, schema: dict, now: datetime, **inputs: str) -> dict | None:
    template = load(name)
    system, user = template.render(now=now.isoformat(timespec="minutes"), weekday=str(now.weekday()), **inputs)
    try:
        result, _ = await bg.complete_json(f"schedule:{uuid4().hex}", template.version, system, user, schema)
        Draft202012Validator(schema).validate(result)
    except (BadModelOutput, ModelFatal, ModelUnavailable, Parked, ValidationError):
        log_event(log, "schedule.parse_unavailable", template=template.version)
        return None
    return result


def _quoted(task_text: str, original: str) -> bool:
    return bool(task_text.strip()) and task_text.strip() in original


async def parse_schedule(bg, text: str, now: datetime) -> dict | None:
    parsed = await _parse(bg, "schedule_parse", PARSE_SCHEMA, now, text=text)
    if not parsed or not parsed["is_schedule"]:
        return None
    if not _FIELDS.keys() <= parsed.keys() or not _quoted(parsed["task_text"], text):
        log_event(log, "schedule.parse_rejected", reason="not_in_request")
        return None
    if not future_rule(parsed["rule"], now):
        log_event(log, "schedule.parse_rejected", reason="invalid_rule")
        return None
    return parsed


async def parse_schedule_edit(bg, old: dict, rest: str, now: datetime) -> dict | None:
    merged = {key: old[key] for key in _FIELDS}
    parsed = await _parse(bg, "schedule_edit", EDIT_SCHEMA, now,
                          old=json.dumps(merged, ensure_ascii=False), rest=rest)
    if not parsed or not parsed["understood"]:
        return None
    changes = {key: parsed[key] for key in _FIELDS if key in parsed}
    if not changes or ("task_text" in changes and not _quoted(changes["task_text"], rest)):
        return None
    merged.update(changes)
    if not future_rule(merged["rule"], now):
        return None
    return {"is_schedule": True, "drawer_hint": None, **merged}
