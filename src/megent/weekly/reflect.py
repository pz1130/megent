"""Weekly reflection runner and handler for `weekly` cards."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from megent.cards import FREE_TEXT, Card, CardService, CardStatus
from megent.db import now_iso, transaction
from megent.habits.cards import revise_habit_in_txn
from megent.habits.scene import scene_key
from megent.harness.limits import SCHEDULE_SUGGEST_STREAK
from megent.history.store import EntryKind, HistoryStore
from megent.i18n import t
from megent.memory.relate import near_same
from megent.memory.store import Draft, RecordStatus, RecordType, SourceRef, SourceRole
from megent.outbox import OutgoingKind
from megent.prompts.templates import load as load_template
from megent.schedules.rules import local_tz
from megent.secrets.redact import Redactor
from megent.weekly.cards import card_fingerprint, queue_card
from megent.weekly.runner import iso_week, week_start
from megent.weekly.textcheck import FORBIDDEN, weekly_text_problem

REFLECT_SCHEMA = {
    "type": "object",
    "required": ["items"],
    "additionalProperties": False,
    "properties": {
        "items": {
            "type": "array",
            "maxItems": 15,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["finding", "evidence", "change", "after"],
                "properties": {
                    "finding": {"type": "string", "minLength": 2, "maxLength": 200},
                    "evidence": {"type": "array", "minItems": 1, "maxItems": 10, "items": {"type": "integer"}},
                    "change": {"enum": ["memory_change", "habit_change", "new_preference"]},
                    "record_id": {"type": "string"},
                    "habit_id": {"type": "string"},
                    "before": {"type": "string", "maxLength": 300},
                    "after": {"type": "string", "minLength": 2, "maxLength": 300},
                },
            },
        },
    },
}


def _short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def _parse_iso(ts: str) -> datetime:
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    dt = datetime.fromisoformat(ts)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


class Reflect:
    """Weekly reflection proposal generator and `weekly` card handler."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        memory,
        habits,
        evidence,
        bg,
        sketch,
        cards: CardService,
        notifier,
        clock=time.time,
        *,
        history=None,
        redactor=None,
        profiles=None,
        schedules=None,
        tz=None,
    ) -> None:
        self._conn = conn
        self._memory = memory
        self._habits = habits
        self._evidence = evidence
        self._bg = bg
        self._sketch = sketch
        self._cards = cards
        self._notifier = notifier
        self._clock = clock
        self._redactor = redactor if redactor is not None else Redactor()
        self._history = history if history is not None else HistoryStore(conn, self._redactor)
        self._profiles = profiles
        self._schedules = schedules
        self._tz = tz

    def suggest_schedules(self, drawer: str, now: float) -> int:
        if self._profiles is None:
            return 0
        tz = self._tz or local_tz()
        cur_ws = week_start(now, tz)
        cur_ws_dt = datetime.fromtimestamp(cur_ws, tz)
        expected_weeks = [
            iso_week((cur_ws_dt - timedelta(days=7 * i)).timestamp(), tz)
            for i in range(SCHEDULE_SUGGEST_STREAK - 1, -1, -1)
        ]
        week_set = set(expected_weeks)

        rows = self._conn.execute(
            "SELECT id, session_id, title, created_at FROM tasks WHERE persona_id='pe_me' AND drawer=? AND origin='user'",
            (drawer,),
        ).fetchall()
        groups: dict[tuple[str, str, str, int], list[tuple[str, datetime, str, str, str]]] = {}
        for tid, sid, title, created_at in rows:
            dt = _parse_iso(created_at).astimezone(tz)
            wk = iso_week(dt.timestamp(), tz)
            if wk not in week_set:
                continue
            prof = self._profiles(tid)
            if not prof:
                continue
            aud = (prof.get("recipient_category") or prof.get("recipient") or "").strip()
            key = (str(prof.get("task_type") or ""), str(prof.get("purpose") or ""), aud, dt.weekday())
            groups.setdefault(key, []).append((wk, dt, tid, sid, title))

        existing_scheds = self._conn.execute(
            "SELECT text, task_text FROM schedules WHERE drawer=? AND status IN ('active','paused')",
            (drawer,),
        ).fetchall()

        queued = 0
        for (task_type, _purpose, _aud, weekday), items in groups.items():
            if {it[0] for it in items} != week_set:
                continue
            items.sort(key=lambda x: x[1])
            latest_wk, latest_dt, latest_tid, latest_sid, latest_title = items[-1]
            if any(
                near_same(stext, latest_title) or near_same(stask, latest_title)
                for stext, stask in existing_scheds
            ):
                continue
            secs = sorted(it[1].hour * 3600 + it[1].minute * 60 + it[1].second for it in items)
            med_hour = secs[len(secs) // 2] // 3600
            time_str = f"{med_hour:02d}:00"

            entry_row = self._conn.execute(
                "SELECT id FROM entries WHERE session_id=? AND kind='user_message' AND role='user' AND deleted=0 "
                "ORDER BY id ASC LIMIT 1",
                (latest_sid,),
            ).fetchone()
            entry_id = int(entry_row[0]) if entry_row else None

            norm_what = " ".join(latest_title.split()).casefold()
            fp = card_fingerprint(f"schedule_suggest:{task_type}:{weekday}:{norm_what}")
            payload = {
                "what": latest_title,
                "weekday": weekday,
                "time": time_str,
                "streak": SCHEDULE_SUGGEST_STREAK,
                "task_id": latest_tid,
                "session_id": latest_sid,
                "entry_id": entry_id,
            }
            if queue_card(self._conn, drawer, "reflect", "schedule_suggest", fp, SCHEDULE_SUGGEST_STREAK, payload):
                queued += 1
        return queued

    async def run(self, run_id: int, drawer: str) -> int:
        queued = self.suggest_schedules(drawer, self._clock())
        self._evidence.stale_prefs(drawer, self._clock())
        ev_list = self._evidence.open(drawer)
        if not ev_list:
            return queued

        records = self._memory.find(drawers=[drawer], statuses=[RecordStatus.ACTIVE, RecordStatus.DISPUTED, RecordStatus.GUESS])
        rec_map = {r.id: r for r in records}
        rec_versions = {r.id: r.version for r in records}

        habit_rows = self._conn.execute(
            "SELECT h.record_id, h.drawer, h.task_type, h.audience, h.recipient, h.recipient_category, "
            "       h.purpose, h.language, h.aspect, m.content, m.version "
            "FROM habits h JOIN memory_records m ON m.id=h.record_id "
            "WHERE h.persona_id='pe_me' AND m.persona_id='pe_me' AND h.drawer=? AND m.status='active'",
            (drawer,),
        ).fetchall()
        habit_map = {
            r[0]: {
                "record_id": r[0],
                "drawer": r[1],
                "task_type": r[2],
                "audience": r[3],
                "recipient": r[4],
                "recipient_category": r[5],
                "purpose": r[6],
                "language": r[7],
                "aspect": r[8],
                "content": r[9],
                "version": int(r[10]),
            }
            for r in habit_rows
        }
        habit_versions = {hid: h["version"] for hid, h in habit_map.items()}

        tmpl = load_template("reflect")
        ev_lines = "\n".join(
            f"[#{e['id']}] ({e['kind']}, ref={e['ref']}) {json.dumps(e['detail'], ensure_ascii=False)}"
            for e in ev_list
        )
        rec_lines = "\n".join(f"[{r.id}] ({r.block}) {r.content}" for r in records) or "（无）"
        hab_lines = "\n".join(f"[{hid}] ({h['aspect']}) {h['content']}" for hid, h in habit_map.items()) or "（无）"
        system, user = tmpl.render(evidence=ev_lines, records=rec_lines, habits=hab_lines)
        data, _ = await self._bg.complete_json(f"reflect:{run_id}:{drawer}", tmpl.version, system, user, REFLECT_SCHEMA)

        ev_by_id = {e["id"]: e for e in ev_list}
        model_queued = 0
        for item in data.get("items") or ():
            if self._try_queue_item(drawer, item, ev_by_id, rec_map, rec_versions, habit_map, habit_versions):
                model_queued += 1

        with transaction(self._conn):
            self._evidence.mark_used_in_txn([e["id"] for e in ev_list], run_id)
        return queued + model_queued

    def _has_open_habit_card(self, habit: dict) -> bool:
        hid = habit["record_id"]
        target_scene = scene_key(habit)
        for card in self._cards.open_cards():
            if card.kind not in ("habit", "habit_edit", "habit_revise"):
                continue
            if card.data.get("previous") == hid:
                return True
            if card.data.get("previous") is None and tuple(card.data.get("scene", ())) == target_scene:
                return True
        return False

    def _try_queue_item(
        self,
        drawer: str,
        item: dict,
        ev_by_id: dict[int, dict],
        rec_map: dict,
        rec_versions: dict[str, int],
        habit_map: dict[str, dict],
        habit_versions: dict[str, int],
    ) -> bool:
        ev_ids = list(dict.fromkeys(int(x) for x in (item.get("evidence") or ())))
        if not ev_ids or any(eid not in ev_by_id for eid in ev_ids):
            return False
        finding = str(item.get("finding") or "").strip()
        before = str(item.get("before") or "").strip()
        after = str(item.get("after") or "").strip()
        change = item.get("change")
        if not finding or not after:
            return False
        if FORBIDDEN.search(finding) or (before and FORBIDDEN.search(before)):
            return False
        if weekly_text_problem(after, self._redactor) is not None:
            return False

        examples = [ev_by_id[eid]["ref"] for eid in ev_ids]
        if change == "memory_change":
            rid = item.get("record_id")
            if rid not in rec_map:
                return False
            fp = card_fingerprint(f"memory_change:{rid}:{_short_hash(after)}")
            payload = {
                "finding": finding,
                "examples": examples,
                "before": before or rec_map[rid].content,
                "after": after,
                "record_id": rid,
            }
            return queue_card(
                self._conn,
                drawer,
                "reflect",
                "memory_change",
                fp,
                len(ev_ids),
                payload,
                record_ids=[rid],
                expected={rid: rec_versions[rid]},
            )
        if change == "habit_change":
            hid = item.get("habit_id")
            if hid not in habit_map or self._has_open_habit_card(habit_map[hid]):
                return False
            fp = card_fingerprint(f"habit_change:{hid}:{_short_hash(after)}")
            payload = {
                "finding": finding,
                "examples": examples,
                "before": before or habit_map[hid]["content"],
                "after": after,
                "habit_id": hid,
                "record_id": hid,
            }
            return queue_card(
                self._conn,
                drawer,
                "reflect",
                "habit_change",
                fp,
                len(ev_ids),
                payload,
                record_ids=[hid],
                expected={hid: habit_versions[hid]},
            )
        if change == "new_preference":
            open_seeds = self._conn.execute(
                "SELECT seed FROM ask_items WHERE persona_id='pe_me' AND status IN ('open','asked','later') AND drawer IN (?, 'both')",
                (drawer,),
            ).fetchall()
            if any(near_same(seed, after) for (seed,) in open_seeds):
                return False
            norm_after = " ".join(after.split()).casefold()
            fp = card_fingerprint(f"new_preference:{_short_hash(norm_after)}")
            payload = {
                "finding": finding,
                "examples": examples,
                "before": "",
                "after": after,
            }
            return queue_card(self._conn, drawer, "reflect", "new_preference", fp, len(ev_ids), payload)
        return False

    def register(self, cards: CardService) -> None:
        cards.on_answer("weekly", self._on_answer, self._after_answer)

    def _on_answer(self, card: Card, option_id: str) -> list[int]:
        wid = card.data.get("weekly_card_id")
        if wid is None:
            return []
        wrow = self._conn.execute(
            "SELECT drawer, source, fingerprint, kind, data FROM weekly_cards WHERE id=?", (wid,)
        ).fetchone()
        if wrow is None:
            return []
        drawer, source, fp, wkind, raw_wdata = wrow
        wdata = json.loads(raw_wdata)
        now = now_iso()

        if option_id == "decline":
            self._conn.execute("UPDATE weekly_cards SET status='declined', decided_at=? WHERE id=?", (now, wid))
            self._conn.execute(
                "INSERT OR IGNORE INTO weekly_declined (drawer, source, fingerprint, declined_at) VALUES (?,?,?,?)",
                (drawer, source, fp, now),
            )
            return []

        if option_id == "still":
            self._conn.execute("UPDATE weekly_cards SET status='declined', decided_at=? WHERE id=?", (now, wid))
            return []

        if option_id == FREE_TEXT:
            new_after = (card.answer or "").strip()
            if not new_after or weekly_text_problem(new_after, self._redactor) is not None:
                return self._keep_open_with_hint(card)
        else:
            new_after = None

        targets = card.data.get("targets")
        if targets is None:
            targets = wdata.get("targets", [])
        if not self._targets_fresh(targets):
            self._conn.execute("UPDATE weekly_cards SET status='void', decided_at=? WHERE id=?", (now, wid))
            oid = self._cards.void_with_prompt_in_txn(card.id, {"text_key": "weekly.stale", "params": {}})
            return [oid]

        chosen_after = new_after if new_after is not None else card.data.get("after", "")
        via = card.answered_via or "client"
        out_ids = self._apply_choice(wid, wkind, drawer, chosen_after, card.data, option_id, via)
        new_status = "edited" if option_id == FREE_TEXT else "accepted"
        self._conn.execute("UPDATE weekly_cards SET status=?, decided_at=? WHERE id=?", (new_status, now, wid))
        return out_ids

    def _keep_open_with_hint(self, card: Card) -> list[int]:
        self._conn.execute(
            "UPDATE cards SET status='open', answered_via=NULL, answer=NULL, answered_at=NULL WHERE id=?",
            (card.id,),
        )
        resolved_oids = [
            r[0]
            for r in self._conn.execute(
                "SELECT id FROM outgoing "
                "WHERE kind='card_update' AND json_extract(body,'$.card_id')=? "
                "  AND json_extract(body,'$.text_key') LIKE 'card.resolved_in.%' "
                "  AND NOT EXISTS (SELECT 1 FROM outbox WHERE outgoing_id=outgoing.id AND status!='pending')",
                (card.id,),
            ).fetchall()
        ]
        if resolved_oids:
            ph = ",".join("?" * len(resolved_oids))
            self._conn.execute(f"DELETE FROM outbox WHERE outgoing_id IN ({ph})", resolved_oids)
            self._conn.execute(f"DELETE FROM outgoing WHERE id IN ({ph})", resolved_oids)
        oid = self._notifier.enqueue(
            card.task_id, OutgoingKind.TEXT, {"text_key": "weekly.edit_hint", "params": {}}, purpose="weekly"
        )
        return [oid]

    def _targets_fresh(self, targets: list[dict]) -> bool:
        for tgt in targets:
            row = self._conn.execute(
                "SELECT version, status, drawer FROM memory_records WHERE id=?", (tgt["record_id"],)
            ).fetchone()
            if (
                row is None
                or int(row[0]) != int(tgt["version"])
                or str(row[1]) != str(tgt["status"])
                or str(row[2]) != str(tgt["drawer"])
            ):
                return False
        return True

    def _review_user_entry(self, text: str, via: str) -> int:
        from megent.control.router import REVIEW_SESSION_OWNER

        row = self._conn.execute("SELECT id FROM sessions WHERE kind='review' ORDER BY created_at, rowid LIMIT 1").fetchone()
        session_id = row[0] if row else self._history.new_session(REVIEW_SESSION_OWNER, kind="review")
        return self._history.append(session_id, EntryKind.USER_MESSAGE, {"text": text}, role="user", channel=via)

    def _apply_choice(
        self,
        wid: int,
        wkind: str,
        drawer: str,
        chosen_after: str,
        data: dict,
        option_id: str,
        via: str,
    ) -> list[int]:
        if wkind == "memory_change":
            rid = data["record_id"]
            rec = self._memory.get(rid)
            src_text = t("weekly.accepted_source", after=chosen_after)
            eid = self._review_user_entry(src_text, via)
            start = src_text.rindex(chosen_after)
            src = SourceRef(
                kind="entry",
                role=SourceRole.USER,
                entry_id=eid,
                char_start=start,
                char_end=start + len(chosen_after),
            )
            upd = self._memory.update(
                f"weekly:{wid}:upd",
                rid,
                expected_version=rec.version,
                changes={"content": chosen_after, "confirmed": True},
                reason="weekly_card",
            )
            self._memory.add_source(f"weekly:{wid}:src", rid, upd.version, src, chosen_after[:200])
        elif wkind == "habit_change":
            hid = data["habit_id"]
            revise_habit_in_txn(self._conn, self._memory, self._history, hid, chosen_after, via, f"weekly:{wid}:habit")
        elif wkind == "new_preference":
            src_text = t("weekly.accepted_source", after=chosen_after)
            eid = self._review_user_entry(src_text, via)
            start = src_text.rindex(chosen_after)
            src = SourceRef(
                kind="entry",
                role=SourceRole.USER,
                entry_id=eid,
                char_start=start,
                char_end=start + len(chosen_after),
            )
            self._memory.create(
                f"weekly:{wid}:newpref",
                Draft(
                    type=RecordType.PREFERENCE,
                    content=chosen_after,
                    drawer=drawer,
                    block="working",
                    status=RecordStatus.ACTIVE,
                    confirmed=True,
                    sources=(src,),
                    quotes=(chosen_after[:200],),
                ),
            )
        elif wkind == "same_meaning":
            rids = data["record_ids"]
            keep = self._memory.get(rids[0])
            drop = self._memory.get(rids[1])
            src_text = t("weekly.accepted_source", after=chosen_after)
            eid = self._review_user_entry(src_text, via)
            start = src_text.rindex(chosen_after)
            src = SourceRef(
                kind="entry",
                role=SourceRole.USER,
                entry_id=eid,
                char_start=start,
                char_end=start + len(chosen_after),
            )
            upd = self._memory.update(
                f"weekly:{wid}:sm_upd",
                keep.id,
                expected_version=keep.version,
                changes={"content": chosen_after, "confirmed": True},
                reason="weekly_same_meaning",
            )
            cur_ver = upd.version
            res = self._memory.add_source(f"weekly:{wid}:sm_acc", keep.id, cur_ver, src, chosen_after[:200])
            cur_ver = res.version
            for idx, dsrc in enumerate(drop.sources):
                q = drop.quotes[idx] if idx < len(drop.quotes) else None
                res = self._memory.add_source(f"weekly:{wid}:sm_src:{idx}", keep.id, cur_ver, dsrc, q)
                cur_ver = res.version
            self._memory.set_status(
                f"weekly:{wid}:sm_sup",
                drop.id,
                drop.version,
                RecordStatus.SUPERSEDED,
                "weekly_same_meaning",
            )
        elif wkind == "still_doing" and option_id == "ended":
            today = datetime.now(timezone.utc).date().isoformat()
            for rid in data.get("record_ids") or ():
                rec = self._memory.get(rid)
                self._memory.update(
                    f"weekly:{wid}:end:{rid}",
                    rid,
                    expected_version=rec.version,
                    changes={"valid_to": today},
                    reason="project_ended",
                )
        elif wkind == "schedule_suggest" and option_id == "accept" and self._schedules is not None:
            what = data["what"]
            eid = None
            if data.get("task_id"):
                row = self._conn.execute(
                    "SELECT e.id FROM entries e JOIN tasks t ON t.session_id=e.session_id "
                    "WHERE t.id=? AND e.kind='user_message' AND e.role='user' AND e.deleted=0 "
                    "ORDER BY e.id ASC LIMIT 1",
                    (data["task_id"],),
                ).fetchone()
                eid = int(row[0]) if row else None
            if eid is None and data.get("entry_id") is not None:
                row = self._conn.execute(
                    "SELECT id FROM entries WHERE id=? AND deleted=0",
                    (data["entry_id"],),
                ).fetchone()
                eid = int(row[0]) if row else None
            if eid is None:
                eid = self._review_user_entry(t("weekly.accepted_source", after=what), via)
            _, oid = self._schedules.propose_in_txn(
                what,
                eid,
                {
                    "is_schedule": True,
                    "kind": "task",
                    "rule": {"type": "weekly", "days": [int(data["weekday"])], "time": str(data["time"])},
                    "task_text": what,
                    "drawer_hint": drawer,
                },
                drawer=drawer,
            )
            return [oid]
        return []

    async def _after_answer(self, card: Card, option_id: str) -> None:
        if card.status is not CardStatus.ANSWERED:
            return
        wkind = card.data.get("weekly_kind")
        if option_id in ("decline", "still"):
            return
        if wkind == "schedule_suggest":
            await self._cards.push("home.changed", {})
            return
        if wkind in ("memory_change", "habit_change", "new_preference", "same_meaning", "still_doing"):
            if self._sketch is not None:
                await self._sketch.regenerate()
