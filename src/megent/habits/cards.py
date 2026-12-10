"""Review habit proposals and revisions supported by distinct tasks."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections import defaultdict

from megent.cards import FREE_TEXT, Card, CardOption
from megent.db import now_iso, transaction
from megent.drawers import Drawer
from megent.habits.observe import learning_enabled, usable_practice
from megent.habits.profile import BACKGROUND_ERRORS
from megent.habits.scene import describe, habit_fits, rows_as_dicts, scene_key
from megent.harness.limits import HABIT_DAILY_CARDS, HABIT_MIN_OBSERVATIONS
from megent.history.store import EntryKind
from megent.i18n import t
from megent.logs import log_event
from megent.memory.store import Draft, RecordStatus, RecordType, SourceRef, SourceRole
from megent.personas import DEFAULT_PERSONA
from megent.prompts.templates import load

log = logging.getLogger("megent.habits.cards")

WORK_CATEGORIES = {
    "zh": ("同事", "上级", "下属", "供应商", "审计", "客户", "外部合作方"),
    "en": ("colleague", "manager", "report", "vendor", "auditor", "client", "partner"),
}
_CATEGORIES = WORK_CATEGORIES["zh"] + WORK_CATEGORIES["en"]
FREE_TEXT_CARD_KINDS = frozenset({"task_question", "habit_edit"})
_CARD_KINDS = frozenset({"habit", "habit_edit", "habit_revise"})
PROPOSE_SCHEMA = {
    "type": "object",
    "required": ["consistent", "practice", "context", "counter_examples", "suggested_category"],
    "additionalProperties": False,
    "properties": {
        "consistent": {"type": "boolean"},
        "practice": {"type": "string", "maxLength": 200},
        "context": {"type": "string", "maxLength": 100},
        "counter_examples": {"type": "integer", "minimum": 0},
        "suggested_category": {"type": ["string", "null"]},
    },
}


def scene_drawer(scene) -> Drawer:
    return Drawer.parse(scene[0])


def evidence_key(row) -> str:
    return row["occasion"] or f"{row['source']}:{row['source_ref']}"


def evidence_count(rows) -> int:
    return len({evidence_key(row) for row in rows})


def _practice_hash(practice: str) -> str:
    return hashlib.sha256(practice.encode()).hexdigest()


def _options(*options: str) -> list[CardOption]:
    return [CardOption(name, label_key=f"habit.option.{name}") for name in options]


def _text(key: str, **params) -> dict:
    return {"text_key": key, "params": params}


def revise_habit_in_txn(
    conn,
    memory,
    history,
    old_record_id: str,
    practice: str,
    via: str,
    request: str,
    *,
    context: str | None = None,
    template_version: str | None = None,
    evidence: int | None = None,
    counter_examples: int | None = None,
) -> str:
    """Create a superseding HABIT record inside an active transaction and update `habits`."""
    from megent.control.router import REVIEW_SESSION_OWNER

    old_rec = memory.get(old_record_id)
    hrows = rows_as_dicts(conn.execute("SELECT * FROM habits WHERE record_id=?", (old_record_id,)))
    if not hrows:
        raise KeyError(old_record_id)
    old_h = hrows[0]

    row = conn.execute("SELECT id FROM sessions WHERE kind='review' ORDER BY created_at, rowid LIMIT 1").fetchone()
    session_id = row[0] if row else history.new_session(REVIEW_SESSION_OWNER, kind="review")
    source_text = t("habit.accepted_source", practice=practice)
    entry_id = history.append(session_id, EntryKind.USER_MESSAGE, {"text": source_text}, role="user", channel=via)
    start = source_text.rindex(practice)
    source = SourceRef(
        kind="entry",
        role=SourceRole.USER,
        char_start=start,
        char_end=start + len(practice),
        entry_id=entry_id,
    )
    block = old_rec.block or ("working" if old_h["aspect"] == "content" else "speaking")
    result = memory.create(
        request,
        Draft(
            type=RecordType.HABIT,
            content=practice,
            drawer=old_rec.drawer,
            block=block,
            sub_item=old_rec.sub_item,
            status=RecordStatus.ACTIVE,
            sources=(source,),
            quotes=(practice,),
            confirmed=True,
            context=old_rec.context if context is None else context,
            supersedes=old_record_id,
            template_version=template_version,
            persona_id=old_rec.persona_id,
        ),
    )
    at = now_iso()
    record = memory.get(old_record_id)
    changed = memory.update(f"{request}:valid_to", old_record_id, record.version, {"valid_to": at[:10]})
    memory.set_status(f"{request}:supersede", old_record_id, changed.version, RecordStatus.SUPERSEDED, "habit revised")
    conn.execute("DELETE FROM habits WHERE record_id=?", (old_record_id,))
    conn.execute(
        "INSERT INTO habits (record_id, drawer, task_type, audience, recipient, recipient_category, purpose,"
        " language, aspect, evidence, counter_examples, created_at, persona_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            result.record_id,
            old_h["drawer"],
            old_h["task_type"],
            old_h["audience"],
            old_h["recipient"],
            old_h["recipient_category"],
            old_h["purpose"],
            old_h["language"],
            old_h["aspect"],
            old_h["evidence"] if evidence is None else evidence,
            old_h["counter_examples"] if counter_examples is None else counter_examples,
            at,
            old_h.get("persona_id", old_rec.persona_id),
        ),
    )
    return result.record_id


class HabitCards:
    def __init__(self, conn, memory, history, cards, bg, settings):
        self.conn = conn
        self.memory = memory
        self.history = history
        self.cards = cards
        self.bg = bg
        self.settings = settings
        self._lock = asyncio.Lock()
        for kind in _CARD_KINDS:
            cards.on_answer(kind, self._answer)

    @property
    def _template(self):
        return load("habit_propose")

    def _groups(self):
        fresh, revisions = defaultdict(list), defaultdict(list)
        rows = rows_as_dicts(self.conn.execute(
            "SELECT * FROM habit_observations WHERE support_only=0 AND used_in_card IS NULL ORDER BY id"))
        for row in rows:
            persona = row.get("persona_id", DEFAULT_PERSONA)
            if row["against_habit"]:
                revisions[(persona, row["drawer"], row["against_habit"])].append(row)
            elif not row["supports_habit"]:
                fresh[(persona, *scene_key(row))].append(row)
        yield from ((rows, old) for (_, _, old), rows in revisions.items())
        yield from ((rows, None) for rows in fresh.values())

    def _habit(self, record_id: str) -> dict | None:
        rows = rows_as_dicts(self.conn.execute(
            "SELECT h.*, m.content FROM habits h JOIN memory_records m ON m.id=h.record_id"
            " WHERE h.record_id=? AND m.drawer=h.drawer AND m.status='active'", (record_id,)))
        return rows[0] if rows else None

    def _has_habit(self, row: dict) -> bool:
        persona = row.get("persona_id", DEFAULT_PERSONA)
        if row["recipient"] and not row["recipient_category"]:
            confirmed = self.conn.execute(
                "SELECT category FROM recipient_categories WHERE drawer=? AND recipient=?",
                (row["drawer"], row["recipient"].lower())).fetchone()
            if confirmed:
                row = {**row, "recipient_category": confirmed[0]}
        habits = rows_as_dicts(self.conn.execute(
            "SELECT h.* FROM habits h JOIN memory_records m ON m.id=h.record_id"
            " WHERE h.drawer IN (?, 'both') AND h.aspect=? AND h.persona_id=? AND m.persona_id=h.persona_id"
            " AND m.drawer=h.drawer AND m.status NOT IN ('deleted','superseded')",
            (row["drawer"], row["aspect"], persona)))
        return any(habit_fits(habit, row) for habit in habits)

    def _blocked(self, scene: tuple, practice: str | None = None, *, persona: str = DEFAULT_PERSONA) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM habit_blocks WHERE persona_id=? AND drawer=? AND task_type=? AND audience=? AND audience_value=?"
            " AND purpose=? AND language=? AND aspect=? AND (scope='kind' OR practice_hash=?)",
            (persona, *scene, _practice_hash(practice) if practice is not None else None)).fetchone() is not None

    def _open(self, scene: tuple, previous: str | None, *, persona: str = DEFAULT_PERSONA) -> bool:
        return any(
            card.kind in _CARD_KINDS and card.data.get("persona_id", DEFAULT_PERSONA) == persona and (
                card.data.get("previous") == previous if previous is not None
                else card.data.get("previous") is None and tuple(card.data.get("scene", ())) == scene
            )
            for card in self.cards.open_cards())

    def _observations(self, ids: list[int]) -> list[dict]:
        return rows_as_dicts(self.conn.execute(
            "SELECT * FROM habit_observations WHERE id IN (SELECT value FROM json_each(?)) ORDER BY id",
            (json.dumps(ids),)))

    async def run_once(self) -> int:
        async with self._lock:
            count = 0
            for rows, previous in self._groups():
                if not learning_enabled(self.settings) or count >= HABIT_DAILY_CARDS:
                    break
                context = rows[0]
                persona = context.get("persona_id", DEFAULT_PERSONA)
                scene = scene_key(context)
                if (not learning_enabled(self.settings, context["task_type"])
                        or evidence_count(rows) < HABIT_MIN_OBSERVATIONS
                        or self._blocked(scene, persona=persona)
                        or self._open(scene, previous, persona=persona)):
                    continue
                old = self._habit(previous) if previous else None
                if previous:
                    if old is None or old["paused"] or old["aspect"] != context["aspect"] or old.get("persona_id", DEFAULT_PERSONA) != persona:
                        continue
                elif self._has_habit(context):
                    continue
                count += await self._propose(rows, scene, previous, old)
            return count

    async def _propose(self, rows: list[dict], scene: tuple, previous: str | None, old: dict | None) -> int:
        row = rows[0]
        ids = [r["id"] for r in rows]
        evidence = [{"occasion": evidence_key(r), "observation": r["observed"]} for r in rows]
        system, user = self._template.render(
            categories=", ".join(_CATEGORIES),
            context=json.dumps({key: row[key] for key in ("task_type", "recipient", "recipient_category",
                                                        "purpose", "language", "aspect")}, ensure_ascii=False),
            observations=json.dumps(evidence, ensure_ascii=False))
        try:
            result, _ = await self.bg.complete_json(
                f"habit_propose:{ids[0]}", self._template.version, system, user, PROPOSE_SCHEMA)
        except BACKGROUND_ERRORS as error:
            log_event(log, "habits.proposal_skipped", error_type=type(error).__name__)
            return 0
        result = self.history.redactor.redact_obj(result)
        practice = result["practice"].strip()
        if not result["consistent"] or not usable_practice(practice):
            return 0
        category = result["suggested_category"]
        if (previous or row["recipient_category"] or not row["recipient"] or category not in _CATEGORIES):
            category = None
        context = dict(old or row)
        if category:
            context["recipient_category"] = category
        hint = result["context"].strip()
        label = describe(context)
        if hint and usable_practice(hint):
            label = f"{label} · {hint}"
        count = evidence_count(rows)
        counter = min(result["counter_examples"], len(rows))
        persona = row.get("persona_id", DEFAULT_PERSONA)
        data = {"scene": scene, "practice": practice, "obs_ids": ids, "previous": previous,
                "suggested_category": category, "counter_examples": counter, "context": label,
                "persona_id": persona}
        with transaction(self.conn):
            if (not learning_enabled(self.settings, row["task_type"]) or self._observations(ids) != rows
                    or self._blocked(scene, practice, persona=persona)
                    or self._open(scene, previous, persona=persona)):
                return 0
            if previous:
                if self._habit(previous) != old:
                    return 0
                kind, prompt = "habit_revise", _text("habit.revise_card", n=count, old=old["content"], new=practice)
                options = _options("accept", "reject")
            else:
                if self._has_habit(row) or (category and self._has_habit(context)):
                    return 0
                kind = "habit"
                prompt = _text("habit.card", practice=practice, context=label, n=count,
                               counter=str(counter) if counter else t("habit.no_counter"))
                options = _options("accept", "edit", "reject", "never")
            card_id, outgoing_id = self.cards.create_in_txn(None, kind, prompt, options, data=data)
            self.conn.executemany("UPDATE habit_observations SET used_in_card=? WHERE id=?",
                                  [(card_id, i) for i in ids])
        await self.cards.notifier.announce(outgoing_id)
        await self.cards.push("home.changed", {})
        return 1

    def _answer(self, card: Card, option_id: str) -> list[int]:
        data = card.data
        observations = self._observations(data["obs_ids"])
        if len(observations) != len(data["obs_ids"]):
            return []
        if data["previous"] and self._habit(data["previous"]) is None:
            return []
        if option_id in {"reject", "never"}:
            scene = (str(scene_drawer(data["scene"])), *data["scene"][1:])
            persona = data.get("persona_id", DEFAULT_PERSONA)
            self.conn.execute(
                "INSERT OR IGNORE INTO habit_blocks (persona_id, drawer, task_type, audience, audience_value, purpose, language,"
                " aspect, scope, practice_hash, at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (persona, *scene, "kind" if option_id == "never" else "this",
                 "" if option_id == "never" else _practice_hash(data["practice"]), now_iso()))
        elif option_id == "edit":
            _, oid = self.cards.create_in_txn(
                None, "habit_edit", _text("habit.edit_card", practice=data["practice"]), _options("back"),
                data={**data, "free_text": True, "draft": data["practice"]})
            return [oid]
        elif option_id == "back":
            # 改主意不改了：原样再开一张「认可 / 修改 / 拒绝 / 不再提」的卡。
            keep = {k: v for k, v in data.items() if k not in {"free_text", "draft"}}
            counter = data["counter_examples"]
            prompt = _text("habit.card", practice=data["practice"], context=data["context"],
                           n=evidence_count(observations),
                           counter=str(counter) if counter else t("habit.no_counter"))
            _, oid = self.cards.create_in_txn(
                None, "habit", prompt, _options("accept", "edit", "reject", "never"), data=keep)
            return [oid]
        elif option_id in {"accept", FREE_TEXT}:
            practice = card.answer.strip() if option_id == FREE_TEXT else data["practice"]
            if usable_practice(practice):
                self._accept(card, practice, observations)
        return []

    def _accept(self, card: Card, practice: str, rows: list[dict]) -> None:
        from megent.control.router import REVIEW_SESSION_OWNER

        data = card.data
        drawer = str(scene_drawer(data["scene"]))
        _, task_type, audience, value, purpose, language, aspect = data["scene"]
        previous = data["previous"]
        old = self._habit(previous) if previous else None
        category = data["suggested_category"]
        if old is not None:
            audience = old["audience"]
            value = old["recipient_category"] if audience == "category" else old["recipient"]
            drawer, task_type, purpose, language, aspect = (
                old["drawer"], old["task_type"], old["purpose"], old["language"], old["aspect"])
        elif category:
            audience, value = "category", category
        recipient = value if audience == "recipient" else None
        if not previous:
            if self._has_habit(rows[0]) or (category and self._has_habit({**rows[0], "recipient_category": category})):
                return

        if old is not None:
            revise_habit_in_txn(
                self.conn,
                self.memory,
                self.history,
                previous,
                practice,
                card.answered_via,
                f"habit:{card.id}",
                context=data["context"],
                template_version=self._template.version,
                evidence=evidence_count(rows),
                counter_examples=data["counter_examples"],
            )
            at = now_iso()
        else:
            row = self.conn.execute(
                "SELECT id FROM sessions WHERE kind='review' ORDER BY created_at, rowid LIMIT 1").fetchone()
            session_id = row[0] if row else self.history.new_session(REVIEW_SESSION_OWNER, kind="review")
            source_text = t("habit.accepted_source", practice=practice)
            entry_id = self.history.append(session_id, EntryKind.USER_MESSAGE, {"text": source_text},
                                           role="user", channel=card.answered_via)
            start = source_text.rindex(practice)
            source = SourceRef(kind="entry", role=SourceRole.USER, char_start=start, char_end=start + len(practice),
                               entry_id=entry_id)
            persona = data.get("persona_id", rows[0].get("persona_id", DEFAULT_PERSONA))
            request = f"habit:{card.id}"
            result = self.memory.create(request, Draft(
                type=RecordType.HABIT, content=practice, drawer=drawer, block="working" if aspect == "content" else "speaking",
                status=RecordStatus.ACTIVE, sources=(source,), quotes=(practice,), confirmed=True, context=data["context"],
                supersedes=None, template_version=self._template.version, persona_id=persona))
            at = now_iso()
            self.conn.execute(
                "INSERT INTO habits (record_id, drawer, task_type, audience, recipient, recipient_category, purpose,"
                " language, aspect, evidence, counter_examples, created_at, persona_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (result.record_id, drawer, task_type, audience, recipient, value if audience == "category" else None,
                 purpose, None if aspect == "language" else language or None, aspect, evidence_count(rows),
                 data["counter_examples"], at, persona))
        if category:
            for address in sorted({r["recipient"].lower() for r in rows if r["recipient"]}):
                self.conn.execute(
                    "INSERT INTO recipient_categories (drawer, recipient, category, confirmed_at) VALUES (?,?,?,?)"
                    " ON CONFLICT (drawer,recipient) DO UPDATE SET category=excluded.category,"
                    " confirmed_at=excluded.confirmed_at", (drawer, address, category, at))
                self.conn.execute(
                    "UPDATE task_profiles SET recipient_category=? WHERE lower(recipient)=?"
                    " AND task_id IN (SELECT id FROM tasks WHERE drawer=?)", (category, address, drawer))
