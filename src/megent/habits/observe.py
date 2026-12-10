"""Turn user revisions and feedback into evidence for a writing habit."""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from itertools import takewhile

from megent.db import now_iso, transaction
from megent.drawers import visible_drawers
from megent.habits.profile import BACKGROUND_ERRORS, PROFILE_FIELDS, TaskProfiler, drop_task_profiles, forget_epoch
from megent.habits.scene import ASPECTS, habit_fits, rows_as_dicts
from megent.harness.inbox import _delivery_text
from megent.harness.turns import is_harness2
from megent.history.store import Entry, EntryKind
from megent.logs import log_event
from megent.memory.checks import PERMISSION_PHRASES
from megent.personas import DEFAULT_PERSONA
from megent.prompts.templates import load
from megent.skills.hint import used_foreign_skill
from megent.tasks.store import TERMINAL, Origin

log = logging.getLogger("megent.habits.observe")

OBSERVE_SCHEMA = {
    "type": "object",
    "required": ["observations"],
    "additionalProperties": False,
    "properties": {
        "observations": {
            "type": "array", "maxItems": 8,
            "items": {
                "type": "object",
                "required": ["aspect", "observed"],
                "additionalProperties": False,
                "properties": {
                    "aspect": {"enum": list(ASPECTS)},
                    "observed": {"type": "string", "minLength": 2, "maxLength": 200},
                    "supports_habit": {"type": ["string", "null"]},
                    "against_habit": {"type": ["string", "null"]},
                },
            },
        },
    },
}


def learning_enabled(settings, task_type: str | None = None) -> bool:
    config = settings.get("habits.learning")
    return not config["paused"] and task_type not in config["off_types"]


def usable_practice(text: str) -> bool:
    return bool(text.strip()) and "[已脱敏:" not in text and not any(
        phrase in text.casefold() for phrase in PERMISSION_PHRASES)


def occasion_of(conn, task_id: str | None) -> str | None:
    if task_id is None:
        return None
    seen = set()
    while task_id not in seen:
        seen.add(task_id)
        row = conn.execute("SELECT follows_task FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None or row[0] is None:
            return task_id
        task_id = row[0]
    return task_id


def _opening(path):
    return list(takewhile(lambda entry: entry.kind is EntryKind.USER_MESSAGE, path))


@dataclass(frozen=True)
class _Feedback:
    task_id: str
    drawer: str
    source_session: str
    task_session: str
    opening: bool
    marker: str
    persona_id: str = DEFAULT_PERSONA


class HabitObserver:
    def __init__(self, conn, history, profiler: TaskProfiler, bg, settings, *, on_unchanged=None):
        self.conn = conn
        self.history = history
        self.profiler = profiler
        self.bg = bg
        self.settings = settings
        self._on_unchanged = on_unchanged
        self._lock = asyncio.Lock()

    @property
    def _template(self):
        return load("habit_observe")

    async def run_once(self) -> int:
        async with self._lock:
            for status in ("compared", "unchanged"):
                drafts = rows_as_dicts(self.conn.execute(
                    "SELECT * FROM drafts_out WHERE observed=0 AND status=? ORDER BY id LIMIT 1", (status,)))
                if drafts:
                    return await self._observe_draft(drafts[0])
            feedback = self._next_feedback()
            return await self._observe_feedback(feedback) if feedback else 0

    def _draft_current(self, draft: dict) -> bool:
        rows = rows_as_dicts(self.conn.execute("SELECT * FROM drafts_out WHERE id=?", (draft["id"],)))
        return rows == [draft]

    def _consume_draft(self, draft: dict) -> None:
        self.conn.execute("UPDATE drafts_out SET body='', final_body=NULL, observed=1 WHERE id=?", (draft["id"],))

    async def _observe_draft(self, draft: dict) -> int:
        task_id = draft["task_id"]
        row = self.conn.execute("SELECT drawer, session_id, persona_id FROM tasks WHERE id=?", (task_id,)).fetchone()
        if (not learning_enabled(self.settings) or row is None or row[0] != draft["drawer"]
                or not self.profiler.can_profile(task_id)
                or any(entry.deleted for entry in self.history.path_to_root(row[1]))):
            self._consume_draft(draft)
            return 0
        persona = row[2]

        epoch = forget_epoch(self.conn)
        unchanged = draft["status"] == "unchanged"
        if unchanged:
            profile = self.profiler.get(task_id)
            observations = (
                []
                if used_foreign_skill(self.conn, task_id)
                else (
                    self._applied(task_id, draft["drawer"], persona=persona)
                    if (profile and learning_enabled(self.settings, profile["task_type"]))
                    else []
                )
            )
        else:
            profile = await self.profiler.ensure_id(task_id)
            if profile is None:
                return 0
            if learning_enabled(self.settings, profile["task_type"]):
                observations = await self._model_observations(
                    str(draft["id"]), draft["drawer"], profile, draft["body"], draft["final_body"] or "",
                    persona=persona)
                if observations is None:
                    return 0
            else:
                observations = []
        source = "unchanged" if unchanged else f"{draft['kind']}_diff"
        with transaction(self.conn):
            if (not self._draft_current(draft) or epoch != forget_epoch(self.conn)
                    or self.conn.execute("SELECT drawer, session_id, persona_id FROM tasks WHERE id=?", (task_id,)).fetchone()
                    != row or (profile is not None and self.profiler.get(task_id) != profile)):
                return 0
            count = self._record(task_id, draft["drawer"], profile, source, str(draft["id"]), observations,
                                 persona=persona)
            self._consume_draft(draft)
        if unchanged and self._on_unchanged is not None:
            await self._on_unchanged(task_id)
        return count

    def _applied(self, task_id: str, drawer: str, *, persona: str = DEFAULT_PERSONA) -> list[dict]:
        return rows_as_dicts(self.conn.execute(
            "SELECT h.aspect, m.content AS observed, h.record_id AS supports_habit"
            " FROM context_ledger l JOIN habits h ON h.record_id=l.object_id"
            " JOIN memory_records m ON m.id=h.record_id"
            " WHERE l.task_id=? AND l.kind='habit' AND h.drawer IN (?,?) AND h.persona_id=?"
            " AND m.persona_id=h.persona_id AND m.drawer=h.drawer AND m.status='active' ORDER BY h.record_id",
            (task_id, *visible_drawers(drawer), persona)))

    def _next_feedback(self) -> _Feedback | None:
        terminal = tuple(str(state) for state in TERMINAL)
        for task_id, drawer, session_id, version, persona_id in self.conn.execute(
            "SELECT t.id, t.drawer, t.session_id, t.prompt_version, t.persona_id FROM tasks t"
            " WHERE t.state IN (?,?,?) AND NOT EXISTS"
            " (SELECT 1 FROM migration_tasks m WHERE m.name='habit_obs:'||t.id) ORDER BY t.rowid", terminal
        ):
            if is_harness2(version):
                return _Feedback(task_id, drawer, session_id, session_id, False, f"habit_obs:{task_id}", persona_id)
        for child_id, child_session, parent_id, drawer, parent_session, version, persona_id in self.conn.execute(
            "SELECT b.id, b.session_id, a.id, a.drawer, a.session_id, a.prompt_version, a.persona_id"
            " FROM tasks b JOIN tasks a ON b.follows_task=a.id AND b.drawer=a.drawer"
            " WHERE b.origin=? AND NOT EXISTS"
            " (SELECT 1 FROM migration_tasks m WHERE m.name='habit_obs_open:'||b.id) ORDER BY b.rowid",
            (Origin.FOLLOWUP.value,),
        ):
            if is_harness2(version):
                return _Feedback(parent_id, drawer, child_session, parent_session, True, f"habit_obs_open:{child_id}",
                                 persona_id)
        return None

    def _feedback_entries(self, feedback: _Feedback) -> list[Entry]:
        path = self.history.path_to_root(feedback.source_session)
        if any(entry.deleted for entry in path):
            return []
        row = self.conn.execute("SELECT feedback_after FROM habit_learning_state WHERE persona_id=?",
                                (feedback.persona_id,)).fetchone()
        cutoff = row[0] if row is not None else 0
        opening = _opening(path)
        candidates = opening if feedback.opening else path[len(opening):]
        return [
            e for e in candidates
            if (e.id > cutoff and e.kind is EntryKind.USER_MESSAGE and e.role == "user" and e.channel != "schedule"
                and e.content.get("text", "").strip() and not self._feedback_seen(e.id))
        ]

    def _feedback_seen(self, entry_id: int) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM habit_observations WHERE source='feedback' AND source_ref=? LIMIT 1",
            (str(entry_id),)).fetchone() is not None

    def _feedback_finish(self, feedback: _Feedback) -> None:
        self.conn.execute("INSERT OR IGNORE INTO migration_tasks (name) VALUES (?)", (feedback.marker,))

    def _delivery(self, feedback: _Feedback) -> str:
        delivery = self.conn.execute(
            "SELECT verified, unverified, not_done, nothing_to_do FROM deliveries WHERE task_id=?",
            (feedback.task_id,)).fetchone()
        messages = (
            entry.content.get("text") for entry in reversed(self.history.path_to_root(feedback.task_session))
            if entry.kind is EntryKind.MODEL_TEXT and not entry.deleted
        )
        mode = self.conn.execute("SELECT mode FROM tasks WHERE id=?", (feedback.task_id,)).fetchone()
        return _delivery_text(delivery, next(messages, None), fast=bool(mode) and mode[0] == "fast")

    async def _observe_feedback(self, feedback: _Feedback) -> int:
        entries = self._feedback_entries(feedback)
        task_path = self.history.path_to_root(feedback.task_session)
        if (not entries or not learning_enabled(self.settings) or not self.profiler.can_profile(feedback.task_id)
                or any(entry.deleted for entry in task_path)):
            self._feedback_finish(feedback)
            return 0
        epoch = forget_epoch(self.conn)
        profile = await self.profiler.ensure_id(feedback.task_id)
        if profile is None:
            return 0
        if learning_enabled(self.settings, profile["task_type"]):
            delivery = self._delivery(feedback)
            theirs = "\n".join(f"[{e.id}] {e.content['text']}" for e in entries)
            observations = await self._model_observations(f"task:{feedback.task_id}", feedback.drawer, profile,
                                                          delivery, theirs, persona=feedback.persona_id)
            if observations is None:
                return 0
        else:
            observations = []
        with transaction(self.conn):
            if (epoch != forget_epoch(self.conn) or self._feedback_entries(feedback) != entries
                    or self.history.path_to_root(feedback.task_session) != task_path
                    or self.profiler.get(feedback.task_id) != profile
                    or self.conn.execute("SELECT 1 FROM tasks WHERE id=? AND drawer=?",
                                         (feedback.task_id, feedback.drawer)).fetchone() is None):
                return 0
            count = self._record(feedback.task_id, feedback.drawer, profile, "feedback", str(entries[0].id),
                                 observations, persona=feedback.persona_id)
            self._feedback_finish(feedback)
        return count

    async def _model_observations(self, job, drawer, profile, ours, theirs, *,
                                  persona: str = DEFAULT_PERSONA) -> list[dict] | None:
        habits = rows_as_dicts(self.conn.execute(
            "SELECT h.*, m.content FROM habits h JOIN memory_records m ON m.id=h.record_id"
            " WHERE h.drawer IN (?,?) AND h.persona_id=? AND m.persona_id=h.persona_id"
            " AND m.drawer=h.drawer AND h.paused=0 AND m.status='active'",
            (*visible_drawers(drawer), persona)))
        matching = {h["record_id"]: h for h in habits if habit_fits(h, profile)}
        fitting = {record_id: h["content"] for record_id, h in matching.items()}
        _OBS_FIELDS = ("task_type", "recipient", "recipient_category", "purpose", "language")
        context = {key: profile.get(key) for key in PROFILE_FIELDS}
        system, user = self._template.render(context=json.dumps(context, ensure_ascii=False),
                                             habits=json.dumps(fitting, ensure_ascii=False),
                                             ours=ours, theirs=theirs)
        try:
            response, _ = await self.bg.complete_json(
                f"habit_observe:{job}", self._template.version, system, user, OBSERVE_SCHEMA)
        except BACKGROUND_ERRORS as error:
            log_event(log, "habits.observation_skipped", error_type=type(error).__name__)
            return None
        observations = []
        for observation in response["observations"]:
            text = self.history.redactor.redact(observation["observed"]).text.strip()
            if len(text) < 2 or not usable_practice(text):
                continue
            clean = {"aspect": observation["aspect"], "observed": text}
            for key in ("supports_habit", "against_habit"):
                value = observation.get(key)
                if value in matching and matching[value]["aspect"] == clean["aspect"]:
                    clean[key] = value
            observations.append(clean)
        return observations

    def _record(self, task_id, drawer, profile, source, source_ref, observations, *,
                persona: str = DEFAULT_PERSONA) -> int:
        if not profile or not observations or not learning_enabled(self.settings, profile["task_type"]):
            return 0
        occasion = occasion_of(self.conn, task_id)
        at = now_iso()
        _OBS_FIELDS = ("task_type", "recipient", "recipient_category", "purpose", "language")
        self.conn.executemany(
            "INSERT INTO habit_observations (drawer, task_id, task_type, recipient, recipient_category, purpose,"
            " language, aspect, observed, source, source_ref, occasion, support_only, supports_habit, against_habit,"
            " template_version, created_at, persona_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(drawer, task_id, *(profile.get(key) for key in _OBS_FIELDS), o["aspect"], o["observed"], source,
              source_ref, occasion, int(source == "unchanged"), o.get("supports_habit"), o.get("against_habit"),
              self._template.version, at, persona) for o in observations])
        return len(observations)



def invalidate_pending_observations(conn, *, persona: str | None = None) -> None:
    """A clear operation also discards all learning input already present at that moment."""
    with transaction(conn):
        if persona is None:
            conn.execute("UPDATE drafts_out SET body='', final_body=NULL, observed=1"
                         " WHERE observed=0 AND status IN ('compared','unchanged')")
            conn.execute(
                "INSERT OR REPLACE INTO habit_learning_state (persona_id, feedback_after) "
                "SELECT id, (SELECT COALESCE(MAX(id),0) FROM entries) FROM personas"
            )
        else:
            conn.execute(
                "UPDATE drafts_out SET body='', final_body=NULL, observed=1 "
                "WHERE observed=0 AND status IN ('compared','unchanged') "
                "AND task_id IN (SELECT id FROM tasks WHERE persona_id=?)",
                (persona,),
            )
            conn.execute(
                "INSERT INTO habit_learning_state (persona_id, feedback_after) "
                "VALUES (?, (SELECT COALESCE(MAX(id),0) FROM entries)) "
                "ON CONFLICT(persona_id) DO UPDATE SET feedback_after=excluded.feedback_after",
                (persona,),
            )

def _drop_observations(conn, predicate: str, args: tuple) -> int:
    removed = [r[0] for r in conn.execute(f"DELETE FROM habit_observations WHERE {predicate} RETURNING id", args)]
    if removed:
        conn.execute("""
            UPDATE cards SET status='void', prompt=?,
                   data=CASE WHEN kind='habit_edit' THEN '{"free_text":true}' ELSE '{}' END
            WHERE status='open' AND kind IN ('habit','habit_edit','habit_revise')
              AND EXISTS (
                  SELECT 1 FROM json_each(cards.data,'$.obs_ids')
                  WHERE value IN (SELECT value FROM json_each(?))
              )
        """, (json.dumps({"text_key": "memory.scrubbed"}), json.dumps(removed)))
    return len(removed)


def drop_for_entries(conn, entry_ids: list[int]) -> int:
    if not entry_ids:
        return 0
    ids = json.dumps(entry_ids)
    with transaction(conn):
        # A followup's opening messages can be evidence for its parent. Remove the whole opening
        # batch if any of those messages was forgotten, because their combined text went to the model.
        feedback = _drop_observations(conn, """
            source='feedback' AND source_ref IN (
                SELECT CAST(value AS TEXT) FROM json_each(?)
                UNION
                SELECT CAST(e.id AS TEXT)
                  FROM entries e JOIN tasks b ON b.session_id=e.session_id AND b.origin=?
                 WHERE e.kind='user_message'
                   AND NOT EXISTS (SELECT 1 FROM entries preceding WHERE preceding.session_id=e.session_id
                                   AND preceding.id<e.id AND preceding.kind<>'user_message')
                   AND EXISTS (
                       SELECT 1 FROM entries forgotten WHERE forgotten.session_id=e.session_id
                       AND forgotten.id IN (SELECT value FROM json_each(?))
                       AND forgotten.kind='user_message'
                       AND NOT EXISTS (SELECT 1 FROM entries preceding WHERE preceding.session_id=e.session_id
                                       AND preceding.id<forgotten.id AND preceding.kind<>'user_message')
                   )
            )
        """, (ids, Origin.FOLLOWUP.value, ids))
        tasks = [row[0] for row in conn.execute(
            "SELECT t.id FROM tasks t JOIN entries e ON e.session_id=t.session_id "
            "WHERE e.id IN (SELECT value FROM json_each(?))", (ids,))]
        if not tasks:
            return feedback
        task_ids = json.dumps(tasks)
        observations = _drop_observations(conn, "task_id IN (SELECT value FROM json_each(?))", (task_ids,))
        drop_task_profiles(conn, tasks)
        return feedback + observations


def drop_for_drafts(conn, draft_ids: list[int]) -> int:
    if not draft_ids:
        return 0
    with transaction(conn):
        return _drop_observations(
            conn, "source IN ('mail_diff','file_diff','unchanged')"
            " AND source_ref IN (SELECT CAST(value AS TEXT) FROM json_each(?))", (json.dumps(draft_ids),))


def drop_for_record(conn, record_id: str) -> None:
    with transaction(conn):
        conn.execute("DELETE FROM habits WHERE record_id=?", (record_id,))
        conn.execute("DELETE FROM habit_skips WHERE record_id=?", (record_id,))
        conn.execute("DELETE FROM context_ledger WHERE kind='habit' AND object_id=?", (record_id,))
        _drop_observations(conn, "supports_habit=? OR against_habit=?", (record_id, record_id))
        conn.execute(
            "UPDATE entries SET deleted=1, content=? WHERE kind=? AND "
            "json_extract(content,'$.skipped_habit_id')=?",
            (json.dumps({"deleted": True}), str(EntryKind.SYSTEM_NOTE), record_id))
