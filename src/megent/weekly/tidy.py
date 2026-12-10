"""Weekly tidy pass: automatic merges, reference repair, and note cleanup."""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

from megent.db import transaction
from megent.harness.limits import (
    NOTE_RETIRE_DAYS,
    NOTES_NEAR_FULL,
    STALE_PROJECT_DAYS,
    TIDY_HISTORY_MAX_CHARS,
)
from megent.logs import log_event
from megent.memory.relate import near_same
from megent.memory.store import Draft, Record, RecordStatus, SourceRef, SourceRole, VersionConflict, WriteRejected
from megent.prompts.templates import load as load_template
from megent.secrets.redact import Redactor
from megent.weekly.cards import card_fingerprint, queue_card
from megent.weekly.textcheck import weekly_text_problem

log = logging.getLogger("megent.weekly.tidy")

CONFLICT_SCHEMA = {
    "type": "object",
    "required": ["memory", "notes"],
    "additionalProperties": False,
    "properties": {
        "memory": {
            "type": "array",
            "maxItems": 20,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["record_id", "new_text", "entry_ids"],
                "properties": {
                    "record_id": {"type": "string"},
                    "new_text": {"type": "string", "minLength": 2, "maxLength": 300},
                    "entry_ids": {"type": "array", "minItems": 1, "maxItems": 5, "items": {"type": "integer"}},
                },
            },
        },
        "notes": {
            "type": "array",
            "maxItems": 20,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["note_id", "action", "basis"],
                "properties": {
                    "note_id": {"type": "string"},
                    "action": {"enum": ["update", "void"]},
                    "new_text": {"type": "string", "maxLength": 300},
                    "basis": {"type": "array", "minItems": 1, "maxItems": 5, "items": {"type": "integer"}},
                },
            },
        },
    },
}

SAME_MEANING_SCHEMA = {
    "type": "object",
    "required": ["pairs"],
    "additionalProperties": False,
    "properties": {
        "pairs": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["a", "b", "same"],
                "additionalProperties": False,
                "properties": {
                    "a": {"type": "string"},
                    "b": {"type": "string"},
                    "same": {"type": "boolean"},
                    "merged": {"type": "string", "maxLength": 300},
                },
            },
        },
    },
}

_NUM_RE = re.compile(r"\d+(?:[.,:/-]\d+)*")
_ZH_NUM_RE = re.compile(r"[〇零一二两三四五六七八九十百千万亿]+")
_LATIN_RE = re.compile(r"@?[A-Za-z][\w.@+-]*")
_MOD_RE = re.compile(
    r"禁止|不要|不用|必须|一定|可以|允许|不|没|无|非|别|勿|未|否|莫|只|仅|"
    r"n't|(?<![A-Za-z])(?:not|no|never|without|only|must|may)(?![A-Za-z])",
    re.IGNORECASE,
)
_PUNCT_WS = re.compile(r"[\s\W]+", re.UNICODE)


def _norm_opt(val: str | None) -> str:
    return (val or "").strip()


def same_scope(a: Record, b: Record) -> bool:
    """Return True if two memory records share all six applicability/scope fields."""
    return all(
        _norm_opt(getattr(a, f)) == _norm_opt(getattr(b, f))
        for f in ("context", "not_applicable", "project", "sub_item", "valid_from", "valid_to")
    )


def _diff_reason(a: str, b: str) -> str | None:
    if _NUM_RE.findall(a) != _NUM_RE.findall(b) or _ZH_NUM_RE.findall(a) != _ZH_NUM_RE.findall(b):
        return "数字"
    ma = Counter(m.lower() for m in _MOD_RE.findall(a))
    mb = Counter(m.lower() for m in _MOD_RE.findall(b))
    if ma != mb:
        return "限定或否定词"
    la = {t.lower() for t in _LATIN_RE.findall(a)}
    lb = {t.lower() for t in _LATIN_RE.findall(b)}
    if la != lb:
        return "英文或邮箱"
    return None


def safe_to_auto_merge(a: str, b: str) -> bool:
    """Return True only when `a` and `b` are character-similar and identical on numbers, qualifiers, and Latin tokens."""
    return near_same(a, b) and _diff_reason(a, b) is None


def _looks_similar_pair(a: str, b: str) -> bool:
    if near_same(a, b):
        return True
    core_a = _PUNCT_WS.sub("", _LATIN_RE.sub("", _NUM_RE.sub("", a)))
    if len(core_a) >= 3 and near_same(_LATIN_RE.sub("◇", a), _LATIN_RE.sub("◇", b)):
        return True
    return False


def _parse_iso(ts: str) -> datetime:
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    dt = datetime.fromisoformat(ts)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class Tidy:
    """Weekly tidy operations per drawer."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        memory,
        notes,
        sketch,
        asklist,
        bg,
        changes,
        clock=time.time,
        *,
        redactor=None,
    ) -> None:
        self._conn = conn
        self._memory = memory
        self._notes = notes
        self._sketch = sketch
        self._asklist = asklist
        self._bg = bg
        self._changes = changes
        self._clock = clock
        self._redactor = redactor if redactor is not None else Redactor()
        self._last_conflict_notes = 0

    def _run_window(self, run_id: int, default_since: str | None = None) -> tuple[str, str]:
        row = self._conn.execute("SELECT since_at, until_at FROM weekly_runs WHERE id=?", (run_id,)).fetchone()
        if row is not None:
            run_since, run_until = str(row[0]), str(row[1])
            since = max(run_since, default_since) if default_since else run_since
            return since, run_until
        now = _utc_iso(self._clock())
        return (default_since or _utc_iso(self._clock() - 7 * 86400)), now

    def _recalled_ids(self, since_iso: str, until_iso: str) -> tuple[set[str], dict[str, int]]:
        rows = self._conn.execute(
            "SELECT hits FROM recall_log WHERE at >= ? AND at < ?",
            (since_iso, until_iso),
        ).fetchall()
        ids: set[str] = set()
        counts: dict[str, int] = {}
        for (hits_json,) in rows:
            for item in json.loads(hits_json):
                rid = item.get("id")
                if isinstance(rid, str):
                    ids.add(rid)
                    counts[rid] = counts.get(rid, 0) + 1
        return ids, counts

    async def run(self, run_id: int, drawer: str) -> dict:
        since_at, until_at = self._run_window(run_id)
        merged = self.merge_near_same(run_id, drawer, since_at)
        refs = await self.fix_refs(run_id, drawer)
        notes_cnt = self.tidy_notes(run_id, drawer, until_at)
        updated = await self.conflicts(run_id, drawer, since_at)
        notes_cnt += self._last_conflict_notes
        await self.same_meaning(drawer, since_at)
        self.still_doing(drawer, self._clock())
        return {"updated": updated, "merged": merged, "notes": notes_cnt, "refs": refs}

    def merge_near_same(self, run_id: int, drawer: str, since_iso: str) -> int:
        since, until = self._run_window(run_id, since_iso)
        recalled, recall_counts = self._recalled_ids(since, until)
        records = self._memory.find(drawers=[drawer], statuses=[RecordStatus.ACTIVE])
        week_ids = {
            r.id
            for r in records
            if (since <= r.created_at < until) or (since <= r.updated_at < until) or (r.id in recalled)
        }
        groups: dict[tuple[str, str, str], list[Record]] = {}
        for r in records:
            groups.setdefault((r.drawer, r.block, str(r.type)), []).append(r)

        superseded: set[str] = set()
        active_by_id = {r.id: r for r in records}
        merged_count = 0

        for grp in groups.values():
            ordered = sorted(grp, key=lambda r: (r.created_at, r.seq))
            for i in range(len(ordered)):
                a_id = ordered[i].id
                if a_id in superseded:
                    continue
                for j in range(i + 1, len(ordered)):
                    b_id = ordered[j].id
                    if b_id in superseded:
                        continue
                    if a_id not in week_ids and b_id not in week_ids:
                        continue
                    keep = active_by_id[a_id]
                    drop = active_by_id[b_id]
                    if not _looks_similar_pair(keep.content, drop.content):
                        continue
                    scope_ok = same_scope(keep, drop)
                    text_diff = _diff_reason(keep.content, drop.content)
                    if not scope_ok or text_diff is not None:
                        diff_label = "适用范围" if not scope_ok else text_diff
                        fp = card_fingerprint(f"same_meaning:{','.join(sorted((keep.id, drop.id)))}")
                        ev = recall_counts.get(keep.id, 0) + recall_counts.get(drop.id, 0)
                        queue_card(
                            self._conn,
                            drawer,
                            "tidy",
                            "same_meaning",
                            fp,
                            max(1, ev),
                            {
                                "finding": f"这两条看起来是同一件事，但{diff_label}不一样，要合并吗",
                                "examples": [],
                                "before": keep.content,
                                "after": drop.content,
                                "record_id": keep.id,
                                "record_ids": [keep.id, drop.id],
                            },
                            record_ids=[keep.id, drop.id],
                        )
                        continue

                    if not near_same(keep.content, drop.content):
                        continue
                    self._auto_merge_memory(run_id, keep, drop, active_by_id)
                    superseded.add(drop.id)
                    merged_count += 1
        return merged_count

    def _auto_merge_memory(
        self,
        run_id: int,
        keep: Record,
        drop: Record,
        active_by_id: dict[str, Record],
    ) -> None:
        old_keep_ver = keep.version
        old_drop_ver = drop.version
        old_drop_status = str(drop.status)
        cur_ver = keep.version
        added_ords: list[int] = []

        with transaction(self._conn):
            next_ord = (
                self._conn.execute(
                    "SELECT COALESCE(MAX(ord), -1) FROM memory_sources WHERE record_id=?",
                    (keep.id,),
                ).fetchone()[0]
            ) + 1
            q_by_ord = dict(
                self._conn.execute("SELECT ord, text FROM memory_quotes WHERE record_id=?", (drop.id,)).fetchall()
            )
            s_ords = [
                r[0]
                for r in self._conn.execute(
                    "SELECT ord FROM memory_sources WHERE record_id=? ORDER BY ord", (drop.id,)
                ).fetchall()
            ]
            for idx, (src, sord) in enumerate(zip(drop.sources, s_ords)):
                res = self._memory.add_source(
                    f"tidy:{run_id}:merge:{keep.id}:{drop.id}:{idx}",
                    keep.id,
                    cur_ver,
                    src,
                    q_by_ord.get(sord),
                )
                cur_ver = res.version
                added_ords.append(next_ord)
                next_ord += 1
            drop_res = self._memory.set_status(
                f"tidy:{run_id}:merge:{keep.id}:{drop.id}:drop",
                drop.id,
                drop.version,
                RecordStatus.SUPERSEDED,
                "tidy_merge",
            )
            self._changes.record_in_txn(
                run_id,
                "merge",
                keep.id,
                before={
                    "keep_id": keep.id,
                    "keep_version": old_keep_ver,
                    "drop_id": drop.id,
                    "drop_version": old_drop_ver,
                    "drop_status": old_drop_status,
                    "added_ords": added_ords,
                    "keep_content": keep.content,
                    "drop_content": drop.content,
                },
                after={
                    "keep_id": keep.id,
                    "keep_version": cur_ver,
                    "keep_status": str(keep.status),
                    "drop_id": drop.id,
                    "drop_version": drop_res.version,
                    "drop_status": str(RecordStatus.SUPERSEDED),
                },
            )
        active_by_id[keep.id] = self._memory.get(keep.id)

    async def fix_refs(self, run_id: int, drawer: str) -> int:
        fixed = 0
        all_rids: set[str] = set()
        if self._sketch is not None:
            for line in self._sketch.lines():
                all_rids.update(line.record_ids)
        for (ids_json,) in self._conn.execute("SELECT record_ids FROM sketch_lines WHERE persona_id='pe_me'").fetchall():
            all_rids.update(json.loads(ids_json))
        if all_rids and self._sketch is not None:
            by_id = {r.id: r for r in self._memory.get_many(all_rids)}
            if any(rid not in by_id or by_id[rid].status is not RecordStatus.ACTIVE for rid in all_rids):
                await self._sketch.regenerate()
                with transaction(self._conn):
                    self._changes.record_in_txn(run_id, "fix_ref", "sketch", {}, {"regenerated": True})
                fixed += 1

        note_rows = self._conn.execute(
            "SELECT id, basis, status, version, topic, content FROM work_notes WHERE persona_id='pe_me' AND drawer=? AND status='active' AND author='agent'",
            (drawer,),
        ).fetchall()
        call_ids = {cid for _, bjson, *_ in note_rows for cid in json.loads(bjson)}
        live_calls: set[int] = set()
        if call_ids:
            ph = ",".join("?" * len(call_ids))
            live_calls = {
                int(r[0])
                for r in self._conn.execute(f"SELECT id FROM tool_calls WHERE id IN ({ph})", list(call_ids)).fetchall()
            }
        for nid, bjson, status, ver, topic, content in note_rows:
            basis = json.loads(bjson)
            if basis and any(cid not in live_calls for cid in basis):
                with transaction(self._conn):
                    self._notes.void(nid)
                    new_ver, new_st = self._conn.execute(
                        "SELECT version, status FROM work_notes WHERE id=?",
                        (nid,),
                    ).fetchone()
                    self._changes.record_in_txn(
                        run_id,
                        "disable_ref",
                        nid,
                        before={"note_id": nid, "status": status, "version": int(ver), "topic": topic, "content": content},
                        after={"note_id": nid, "status": str(new_st), "version": int(new_ver)},
                        basis=basis,
                    )
                fixed += 1
        return fixed

    def tidy_notes(self, run_id: int, drawer: str, now_iso_str: str) -> int:
        rows = self._conn.execute(
            "SELECT id, seq, topic, content, status, version, last_used_at, created_at "
            "FROM work_notes WHERE persona_id='pe_me' AND drawer=? AND status='active' AND author='agent' ORDER BY created_at ASC, seq ASC",
            (drawer,),
        ).fetchall()
        notes_list = [
            {
                "id": r[0],
                "seq": int(r[1]),
                "topic": str(r[2]),
                "content": str(r[3]),
                "status": str(r[4]),
                "version": int(r[5]),
                "last_used_at": r[6],
                "created_at": str(r[7]),
            }
            for r in rows
        ]
        by_id = {n["id"]: n for n in notes_list}
        voided: set[str] = set()
        changed = 0

        by_topic: dict[str, list[dict]] = {}
        for n in notes_list:
            by_topic.setdefault(n["topic"], []).append(n)

        for grp in by_topic.values():
            for i in range(len(grp)):
                aid = grp[i]["id"]
                if aid in voided:
                    continue
                for j in range(i + 1, len(grp)):
                    bid = grp[j]["id"]
                    if bid in voided:
                        continue
                    keep = by_id[aid]
                    drop = by_id[bid]
                    if not near_same(keep["content"], drop["content"]):
                        continue
                    with transaction(self._conn):
                        k_after, d_after, orig_basis, added_evs = self._notes.merge_into(keep["id"], drop["id"])
                        self._changes.record_in_txn(
                            run_id,
                            "note_merge",
                            keep["id"],
                            before={
                                "keep_id": keep["id"],
                                "keep_content": keep["content"],
                                "keep_topic": keep["topic"],
                                "keep_basis": orig_basis,
                                "keep_status": keep["status"],
                                "keep_version": keep["version"],
                                "drop_id": drop["id"],
                                "drop_status": drop["status"],
                                "drop_version": drop["version"],
                                "drop_content": drop["content"],
                                "drop_topic": drop["topic"],
                                "added_event_ids": added_evs,
                            },
                            after={
                                "keep_id": keep["id"],
                                "keep_status": k_after.status,
                                "keep_version": k_after.version,
                                "keep_content": k_after.content,
                                "drop_id": drop["id"],
                                "drop_status": d_after.status,
                                "drop_version": d_after.version,
                            },
                        )
                    by_id[keep["id"]] = {
                        **keep,
                        "content": k_after.content,
                        "status": k_after.status,
                        "version": k_after.version,
                    }
                    voided.add(drop["id"])
                    changed += 1

        cutoff = _parse_iso(now_iso_str) - timedelta(days=NOTE_RETIRE_DAYS)
        remaining = [by_id[n["id"]] for n in notes_list if n["id"] not in voided]
        active_after_retire: list[dict] = []

        for n in remaining:
            ref_at = n["last_used_at"] or n["created_at"]
            if _parse_iso(ref_at) < cutoff:
                self._retire_one(run_id, n)
                changed += 1
            else:
                active_after_retire.append(n)

        if len(active_after_retire) > NOTES_NEAR_FULL:
            excess = len(active_after_retire) - NOTES_NEAR_FULL
            oldest_first = sorted(
                active_after_retire,
                key=lambda n: (_parse_iso(n["last_used_at"] or n["created_at"]), _parse_iso(n["created_at"]), n["seq"]),
            )
            for n in oldest_first[:excess]:
                self._retire_one(run_id, n)
                changed += 1

        return changed

    def _retire_one(self, run_id: int, note: dict) -> None:
        with transaction(self._conn):
            after = self._notes.retire(note["id"])
            self._changes.record_in_txn(
                run_id,
                "note_retire",
                note["id"],
                before={
                    "note_id": note["id"],
                    "status": note["status"],
                    "content": note["content"],
                    "topic": note["topic"],
                    "version": note["version"],
                },
                after={
                    "note_id": note["id"],
                    "status": after.status,
                    "content": after.content,
                    "version": after.version,
                },
            )

    def _terms_overlap(self, a: Record, b: Record) -> bool:
        ta = {s.casefold().strip() for s in a.terms if s.strip()}
        tb = {s.casefold().strip() for s in b.terms if s.strip()}
        if not ta or not tb:
            return False
        return len(ta & tb) * 2 >= min(len(ta), len(tb))

    def _weekly_history(self, drawer: str, since_iso: str, until_iso: str) -> tuple[str, dict[int, tuple[str, str]]]:
        rows = self._conn.execute(
            "SELECT e.id, e.kind, e.role, e.content "
            "FROM entries e "
            "JOIN sessions s ON s.id=e.session_id "
            "LEFT JOIN tasks t ON t.session_id=s.id "
            "LEFT JOIN copyme_sessions cs ON cs.owner=s.task_id "
            "WHERE e.deleted=0 AND e.created_at>=? AND e.created_at<? "
            "  AND COALESCE(t.persona_id, cs.persona_id, 'pe_me')='pe_me' "
            "  AND (t.drawer=? OR s.kind != 'task' OR t.id IS NULL) "
            "  AND ((e.kind='user_message' AND e.role='user') "
            "       OR (e.kind='tool_result' AND json_extract(e.content,'$.name') IN ('MailRead','SearchMaterials'))) "
            "ORDER BY e.created_at DESC, e.id DESC",
            (since_iso, until_iso, drawer),
        ).fetchall()
        lines: list[str] = []
        valid: dict[int, tuple[str, str]] = {}
        total_chars = 0
        for eid, kind, _role, raw in rows:
            data = json.loads(raw)
            if kind == "user_message":
                author = "user"
                text = str(data.get("text", "")).strip()
                line = f"[#{eid} ·用户] {text}"
            else:
                author = "other"
                text = str(data.get("output", "")).strip()
                line = f"[#{eid} · 别人] {text}"
            if not text:
                continue
            if total_chars + len(line) + 1 > TIDY_HISTORY_MAX_CHARS:
                break
            total_chars += len(line) + 1
            lines.append(line)
            valid[int(eid)] = (author, text)
        lines.reverse()
        return "\n".join(lines) or "（无）", valid

    def _weekly_env_records(self, drawer: str, since_iso: str, until_iso: str) -> list[Record]:
        recalled, _ = self._recalled_ids(since_iso, until_iso)
        all_recs = self._memory.find(drawers=[drawer], statuses=[RecordStatus.ACTIVE])
        target_blocks = {"projects", "people", "working"}
        picked = [
            r
            for r in all_recs
            if r.block in target_blocks
            and ((since_iso <= r.created_at < until_iso) or (since_iso <= r.updated_at < until_iso) or r.id in recalled)
        ]
        return picked[:40]

    def _weekly_failed_calls(self, drawer: str, since_iso: str, until_iso: str) -> dict[int, tuple[str, str]]:
        rows = self._conn.execute(
            "SELECT tc.id, tc.tool, COALESCE(json_extract(e.content,'$.output'), '') "
            "FROM tool_calls tc "
            "JOIN tasks t ON t.id=tc.task_id "
            "LEFT JOIN entries e ON e.id=tc.entry_id "
            "WHERE t.drawer=? AND tc.outcome IN ('error','bad_args','refused') "
            "  AND tc.started_at>=? AND tc.started_at<? "
            "ORDER BY tc.id DESC LIMIT 40",
            (drawer, since_iso, until_iso),
        ).fetchall()
        return {int(cid): (str(tool), str(out)[:200]) for cid, tool, out in rows}

    async def conflicts(self, run_id: int, drawer: str, since_iso: str) -> int:
        self._last_conflict_notes = 0
        if self._bg is None:
            return 0
        since, until = self._run_window(run_id, since_iso)
        records = self._weekly_env_records(drawer, since, until)
        notes = [
            {"id": r[0], "topic": str(r[1]), "content": str(r[2]), "status": str(r[3]), "version": int(r[4])}
            for r in self._conn.execute(
                "SELECT id, topic, content, status, version FROM work_notes WHERE persona_id='pe_me' AND drawer=? AND status='active' AND author='agent'",
                (drawer,),
            ).fetchall()
        ]
        failures = self._weekly_failed_calls(drawer, since, until)
        if not records and not (notes and failures):
            return 0

        history_text, valid_entries = self._weekly_history(drawer, since, until)
        rec_map = {r.id: r for r in records}
        rec_versions = {r.id: r.version for r in records}
        note_map = {n["id"]: n for n in notes}

        tmpl = load_template("tidy_conflict")
        system, user = tmpl.render(
            history=history_text,
            records="\n".join(f"[{r.id}] ({r.block}) {r.content}" for r in records) or "（无）",
            notes="\n".join(f"[{n['id']}] [{n['topic']}] {n['content']}" for n in notes) or "（无）",
            failures="\n".join(f"[#{cid}] {tool}: {out}" for cid, (tool, out) in failures.items()) or "（无）",
        )
        data, _ = await self._bg.complete_json(
            f"tidy:{run_id}:{drawer}:conflict", tmpl.version, system, user, CONFLICT_SCHEMA
        )

        updated_mem = 0
        for idx, item in enumerate(data.get("memory") or ()):
            rid = item.get("record_id")
            new_text = str(item.get("new_text", "")).strip()
            eids = [int(x) for x in (item.get("entry_ids") or ())]
            if rid not in rec_map or not eids or any(eid not in valid_entries for eid in eids):
                log_event(log, "tidy.conflict_dropped", reason="bad_ref")
                continue
            if weekly_text_problem(new_text, self._redactor) is not None:
                log_event(log, "tidy.conflict_dropped", reason="text_problem")
                continue
            if self._apply_memory_conflict(run_id, idx, drawer, rec_map[rid], rec_versions[rid], new_text, eids, valid_entries):
                updated_mem += 1

        note_changed = 0
        for item in data.get("notes") or ():
            nid = item.get("note_id")
            action = item.get("action")
            basis = [int(x) for x in (item.get("basis") or ())]
            if nid not in note_map or not basis or any(cid not in failures for cid in basis):
                log_event(log, "tidy.note_conflict_dropped", reason="bad_ref")
                continue
            if self._apply_note_conflict(run_id, note_map[nid], action, str(item.get("new_text", "")).strip(), basis):
                note_changed += 1
        self._last_conflict_notes = note_changed
        return updated_mem

    def _apply_memory_conflict(
        self,
        run_id: int,
        idx: int,
        drawer: str,
        rec: Record,
        expected_ver: int,
        new_text: str,
        eids: list[int],
        valid_entries: dict[int, tuple[str, str]],
    ) -> bool:
        has_other = any(valid_entries[eid][0] != "user" for eid in eids)
        if has_other:
            disputed_id = rec.id
            try:
                other_eid = next(eid for eid in eids if valid_entries[eid][0] != "user")
                other_txt = valid_entries[other_eid][1]
                draft = Draft(
                    type=rec.type,
                    content=new_text,
                    drawer=drawer,
                    block=rec.block,
                    sub_item=rec.sub_item,
                    project=rec.project,
                    sources=(
                        SourceRef(
                            kind="entry",
                            role=SourceRole.OTHER_MATERIAL,
                            entry_id=other_eid,
                            char_start=0,
                            char_end=min(len(other_txt), 80),
                        ),
                    ),
                    quotes=(other_txt[:200],) if other_txt else (),
                    status=RecordStatus.DISPUTED,
                )
                created = self._memory.create(f"tidy:{run_id}:disputed:{rec.id}:{idx}", draft)
                disputed_id = created.record_id
            except WriteRejected:
                log_event(log, "tidy.conflict_disputed_fallback", record_id=rec.id)
            if self._asklist is not None:
                related = [rec.id] if disputed_id != rec.id else ()
                self._asklist.add(
                    block=rec.block,
                    drawer=drawer,
                    origin="disputed",
                    seed=new_text,
                    sub_item=rec.sub_item,
                    record_id=disputed_id,
                    related_ids=related,
                )
            return False

        try:
            with transaction(self._conn):
                upd = self._memory.update(
                    f"tidy:{run_id}:conflict:{rec.id}:{idx}",
                    rec.id,
                    expected_version=expected_ver,
                    changes={"content": new_text},
                    reason="tidy",
                )
                cur_ver = upd.version
                next_ord = (
                    self._conn.execute(
                        "SELECT COALESCE(MAX(ord), -1) FROM memory_sources WHERE record_id=?",
                        (rec.id,),
                    ).fetchone()[0]
                ) + 1
                added_ords: list[int] = []
                for s_idx, eid in enumerate(eids):
                    txt = valid_entries[eid][1]
                    src = SourceRef(
                        kind="entry",
                        role=SourceRole.USER,
                        entry_id=eid,
                        char_start=0,
                        char_end=min(len(txt), 80),
                    )
                    s_res = self._memory.add_source(
                        f"tidy:{run_id}:conflict:{rec.id}:{idx}:src:{s_idx}",
                        rec.id,
                        cur_ver,
                        src,
                        txt[:200] if txt else None,
                    )
                    cur_ver = s_res.version
                    added_ords.append(next_ord)
                    next_ord += 1
                after_rec = self._memory.get(rec.id)
                self._changes.record_in_txn(
                    run_id,
                    "memory_update",
                    rec.id,
                    before={
                        "record_id": rec.id,
                        "content": rec.content,
                        "version": expected_ver,
                        "status": str(rec.status),
                        "added_ords": added_ords,
                    },
                    after={
                        "record_id": rec.id,
                        "content": after_rec.content,
                        "version": after_rec.version,
                        "status": str(after_rec.status),
                    },
                    basis=eids,
                )
            return True
        except VersionConflict:
            log_event(log, "tidy.conflict_dropped", reason="version_conflict")
            return False

    def _apply_note_conflict(self, run_id: int, note: dict, action: str, new_text: str, basis: list[int]) -> bool:
        nid = note["id"]
        if action == "update":
            if not new_text or weekly_text_problem(new_text, self._redactor) is not None:
                log_event(log, "tidy.note_conflict_dropped", reason="text_problem")
                return False
            with transaction(self._conn):
                after = self._notes.tidy_update(nid, new_text)
                self._changes.record_in_txn(
                    run_id,
                    "note_update",
                    nid,
                    before={
                        "note_id": nid,
                        "status": note["status"],
                        "content": note["content"],
                        "topic": note["topic"],
                        "version": note["version"],
                    },
                    after={
                        "note_id": nid,
                        "status": after.status,
                        "content": after.content,
                        "version": after.version,
                    },
                    basis=basis,
                )
            return True
        if action == "void":
            with transaction(self._conn):
                self._notes.void(nid)
                ver, st = self._conn.execute("SELECT version, status FROM work_notes WHERE id=?", (nid,)).fetchone()
                self._changes.record_in_txn(
                    run_id,
                    "note_void",
                    nid,
                    before={
                        "note_id": nid,
                        "status": note["status"],
                        "content": note["content"],
                        "topic": note["topic"],
                        "version": note["version"],
                    },
                    after={"note_id": nid, "status": str(st), "content": note["content"], "version": int(ver)},
                    basis=basis,
                )
            return True
        return False

    async def same_meaning(self, drawer: str, since_iso: str) -> int:
        if self._bg is None:
            return 0
        until_iso = "9999"
        recalled, recall_counts = self._recalled_ids(since_iso, until_iso)
        records = self._memory.find(drawers=[drawer], statuses=[RecordStatus.ACTIVE])
        used_ids = {
            r.id
            for r in records
            if (r.id in recalled) or (r.created_at >= since_iso) or (r.updated_at >= since_iso)
        }
        groups: dict[str, list[Record]] = {}
        for r in records:
            groups.setdefault(r.block, []).append(r)

        declined_fps = {
            r[0]
            for r in self._conn.execute(
                "SELECT fingerprint FROM weekly_declined WHERE drawer=? AND source='tidy'",
                (drawer,),
            ).fetchall()
        }
        open_fps = {
            r[0]
            for r in self._conn.execute(
                "SELECT fingerprint FROM weekly_cards WHERE drawer=? AND source='tidy' AND status IN ('queued','shown')",
                (drawer,),
            ).fetchall()
        }
        blocked_fps = declined_fps | open_fps

        pairs: list[tuple[Record, Record]] = []
        for grp in groups.values():
            ordered = sorted(grp, key=lambda r: (r.created_at, r.seq))
            for i in range(len(ordered)):
                for j in range(i + 1, len(ordered)):
                    a, b = ordered[i], ordered[j]
                    if a.id not in used_ids and b.id not in used_ids:
                        continue
                    if near_same(a.content, b.content):
                        continue
                    if not self._terms_overlap(a, b):
                        continue
                    fp = card_fingerprint(f"same_meaning:{','.join(sorted((a.id, b.id)))}")
                    if fp in blocked_fps:
                        continue
                    pairs.append((a, b))
                    if len(pairs) >= 10:
                        break
                if len(pairs) >= 10:
                    break
            if len(pairs) >= 10:
                break

        if not pairs:
            return 0

        by_id = {r.id: r for r in records}
        expected_versions = {r.id: r.version for r in records}
        pairs_text = "\n".join(f"- a={a.id}: {a.content}\n  b={b.id}: {b.content}" for a, b in pairs)
        tmpl = load_template("tidy_same_meaning")
        system, user = tmpl.render(pairs=pairs_text)
        data, _ = await self._bg.complete_json(
            f"tidy:0:{drawer}:same_meaning", tmpl.version, system, user, SAME_MEANING_SCHEMA
        )

        queued = 0
        for item in data.get("pairs") or ():
            if not item.get("same"):
                continue
            aid = item.get("a")
            bid = item.get("b")
            merged = str(item.get("merged") or "").strip()
            if aid not in by_id or bid not in by_id or not merged:
                continue
            if weekly_text_problem(merged, self._redactor) is not None:
                continue
            a, b = by_id[aid], by_id[bid]
            keep, drop = (a, b) if (a.created_at, a.seq) <= (b.created_at, b.seq) else (b, a)
            fp = card_fingerprint(f"same_meaning:{','.join(sorted((keep.id, drop.id)))}")
            ev = recall_counts.get(keep.id, 0) + recall_counts.get(drop.id, 0)
            ok = queue_card(
                self._conn,
                drawer,
                "tidy",
                "same_meaning",
                fp,
                ev,
                {
                    "finding": "这两条像在说同一件事，合起来吗？",
                    "examples": [],
                    "before": f"{keep.content} / {drop.content}",
                    "after": merged,
                    "record_id": keep.id,
                    "record_ids": [keep.id, drop.id],
                },
                record_ids=[keep.id, drop.id],
                expected={keep.id: expected_versions[keep.id], drop.id: expected_versions[drop.id]},
            )
            if ok:
                queued += 1
        return queued

    def still_doing(self, drawer: str, now: float) -> int:
        now_dt = datetime.fromtimestamp(now, tz=timezone.utc)
        cutoff = now_dt - timedelta(days=STALE_PROJECT_DAYS)
        records = self._memory.find(drawers=[drawer], block="projects", statuses=[RecordStatus.ACTIVE])
        if not records:
            return 0

        groups: dict[str, list[Record]] = {}
        for r in records:
            proj = (r.project or "").strip() or r.content
            groups.setdefault(proj, []).append(r)

        recall_rows = self._conn.execute("SELECT hits, at FROM recall_log").fetchall()
        rec_recall: dict[str, list[datetime]] = {}
        for hits_json, at in recall_rows:
            dt = _parse_iso(at)
            for item in json.loads(hits_json):
                rid = item.get("id")
                if isinstance(rid, str):
                    rec_recall.setdefault(rid, []).append(dt)

        task_rows = self._conn.execute(
            "SELECT project, title, updated_at, created_at FROM tasks WHERE persona_id='pe_me' AND drawer=?",
            (drawer,),
        ).fetchall()

        queued = 0
        for proj, recs in groups.items():
            earliest = min(_parse_iso(r.created_at) for r in recs)
            if earliest >= cutoff:
                continue
            seen = [_parse_iso(r.created_at) for r in recs]
            for r in recs:
                seen.extend(rec_recall.get(r.id, ()))
            for t_proj, t_title, t_upd, t_crt in task_rows:
                if (t_proj and t_proj.strip() == proj) or (t_title and proj in t_title):
                    seen.append(_parse_iso(t_upd or t_crt))
            last_seen = max(seen)
            if last_seen < cutoff:
                days = max(0, int((now_dt - last_seen).total_seconds() // 86400))
                fp = card_fingerprint(f"still_doing:{proj}:{last_seen.date().isoformat()}")
                rids = [r.id for r in recs]
                ok = queue_card(
                    self._conn,
                    drawer,
                    "tidy",
                    "still_doing",
                    fp,
                    1,
                    {"project": proj, "days": days, "record_ids": rids},
                    record_ids=rids,
                )
                if ok:
                    queued += 1
        return queued
