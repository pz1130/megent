"""Classify what the user originally asked for before applying writing habits."""
from __future__ import annotations

import asyncio
import json
import logging

from jsonschema import ValidationError

from megent.db import now_iso, transaction
from megent.habits.scene import PURPOSES, TASK_TYPES, rows_as_dicts
from megent.history.store import EntryKind
from megent.logs import log_event
from megent.models.background import BadModelOutput
from megent.models.gateway import ModelFatal, ModelUnavailable
from megent.prompts.templates import load
from megent.tasks.store import Origin

log = logging.getLogger("megent.habits.profile")

PROFILE_FIELDS = ("task_type", "recipient", "recipient_category", "purpose", "language", "deliverable")
PROFILE_SCHEMA = {
    "type": "object",
    "required": ["task_type", "recipient", "purpose", "language"],
    "additionalProperties": False,
    "properties": {
        "task_type": {"enum": list(TASK_TYPES)},
        "recipient": {"type": ["string", "null"], "maxLength": 200},
        "purpose": {"enum": list(PURPOSES)},
        "language": {"enum": ["zh", "en", "mixed"]},
        "deliverable": {"enum": ["slides", "doc", "sheet", "email", "message", "other"]},
    },
}
BACKGROUND_ERRORS = (BadModelOutput, ModelUnavailable, ModelFatal, ValidationError)


def forget_epoch(conn) -> int:
    return conn.execute("SELECT n FROM forget_epoch").fetchone()[0]


def drop_task_profiles(conn, task_ids: list[str]) -> None:
    conn.execute("""
        WITH RECURSIVE descendants(id) AS (
            SELECT value FROM json_each(?) UNION
            SELECT t.id FROM tasks t JOIN descendants d ON t.follows_task=d.id
        )
        DELETE FROM task_profiles WHERE task_id IN descendants
    """, (json.dumps(task_ids),))


def original_request(history, session_id):
    for entry in history.path_to_root(session_id):
        if entry.kind is EntryKind.USER_MESSAGE and entry.role == "user":
            return entry if not entry.deleted else None
    return None


class TaskProfiler:
    def __init__(self, conn, history, bg):
        self.conn = conn
        self.history = history
        self.bg = bg
        self._lock = asyncio.Lock()

    def get(self, task_id) -> dict | None:
        profiles = rows_as_dicts(self.conn.execute("SELECT * FROM task_profiles WHERE task_id=?", (task_id,)))
        return profiles[0] if profiles else None

    async def ensure(self, task) -> dict | None:
        return await self.ensure_id(task.id)

    def _chain(self, task_id) -> list[dict]:
        # A moved task never inherits a profile from the other drawer.
        return rows_as_dicts(self.conn.execute("""
            WITH RECURSIVE chain(id, origin, follows_task, session_id, drawer) AS (
                SELECT id, origin, follows_task, session_id, drawer FROM tasks WHERE id=?
                UNION
                SELECT t.id, t.origin, t.follows_task, t.session_id, t.drawer
                FROM tasks t JOIN chain c ON t.id=c.follows_task AND t.drawer=c.drawer
                WHERE c.origin=?
            )
            SELECT * FROM chain
        """, (task_id, Origin.FOLLOWUP.value)))

    def can_profile(self, task_id: str) -> bool:
        chain = self._chain(task_id)
        return bool(chain and chain[-1]["origin"] != Origin.FOLLOWUP
                    and original_request(self.history, chain[-1]["session_id"]))

    async def ensure_id(self, task_id) -> dict | None:
        async with self._lock:
            return await self._ensure(task_id)

    async def _ensure(self, task_id) -> dict | None:
        known = self.get(task_id)
        if known is not None:
            return known
        chain = self._chain(task_id)
        if not chain or chain[-1]["origin"] == Origin.FOLLOWUP:
            return None
        root = chain[-1]
        request = original_request(self.history, root["session_id"])
        if request is None:
            return None
        epoch = forget_epoch(self.conn)
        template = load("task_profile")
        profile = self.get(root["id"])
        if profile is None:
            system, user = template.render(text=request.content.get("text") or "",
                                           files=", ".join(request.content.get("files") or ()))
            try:
                profile, _ = await self.bg.complete_json(
                    f"task_profile:{root['id']}", template.version, system, user, PROFILE_SCHEMA)
            except BACKGROUND_ERRORS as error:
                log_event(log, "habits.profile_skipped", task_id=root["id"], error_type=type(error).__name__)
                return None
            profile = self.history.redactor.redact_obj(profile)
        with transaction(self.conn):
            if (epoch != forget_epoch(self.conn) or self._chain(task_id) != chain
                    or original_request(self.history, root["session_id"]) != request):
                return None
            recipient = (profile["recipient"] or "").strip() or None
            if recipient and "@" in recipient:
                recipient = recipient.lower()
            category = self.conn.execute(
                "SELECT category FROM recipient_categories WHERE drawer=? AND recipient=?",
                (root["drawer"], (recipient or "").lower())).fetchone()
            for task in reversed(chain):
                self.conn.execute(
                    "INSERT OR IGNORE INTO task_profiles (task_id, task_type, recipient, recipient_category, "
                    "purpose, language, deliverable, template_version, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (task["id"], profile["task_type"], recipient, category[0] if category else None,
                     profile["purpose"], profile["language"], profile.get("deliverable"), template.version, now_iso()))
        return self.get(task_id)
