"""记忆记录与唯一的写入路径（第 8.2、8.4 节）。

记忆记录是唯一权威。所有写入（create/update/set_status/add_source/erase）走同一条路：
请求编号去重 → 写入检查 → 期望版本号 → 一个事务里提交记录+来源+引用+事件+索引待办 →
写请求编号 → 提交后调 on_change。检索派生自索引，随时可重建。
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum

from megent.db import now_iso, transaction
from megent.memory.index import enqueue_index
from megent.personas import DEFAULT_PERSONA

QUOTE_MAX = 200
# terms 以空格隔开存；各条检索词里本身的空格换成不间断空格，读出时换回来。
_NBSP = "\u00a0"


class RecordType(StrEnum):
    FACT = "fact"
    PREFERENCE = "preference"
    DECISION = "decision"
    HABIT = "habit"


class RecordStatus(StrEnum):
    GUESS = "guess"
    ACTIVE = "active"
    DISPUTED = "disputed"
    SUPERSEDED = "superseded"
    DELETED = "deleted"
    DISABLED = "disabled"
    REVIEW = "review"


SEARCHABLE = frozenset({RecordStatus.ACTIVE, RecordStatus.GUESS, RecordStatus.DISPUTED})


class SourceRole(StrEnum):
    USER = "user"
    USER_MATERIAL = "user_material"
    AGENT_CONFIRMED = "agent_confirmed"
    OTHER_MATERIAL = "other_material"


@dataclass(frozen=True)
class SourceRef:
    kind: str                      # "entry" | "material"
    role: SourceRole
    char_start: int
    char_end: int
    entry_id: int | None = None
    confirm_entry_id: int | None = None
    material_id: str | None = None
    chunk_id: int | None = None
    chunk_loc: str | None = None
    fingerprint: str | None = None


@dataclass(frozen=True)
class Draft:
    type: RecordType
    content: str
    drawer: str                    # "bank" | "personal" | "both"
    block: str
    sources: tuple[SourceRef, ...]
    quotes: tuple[str, ...] = ()
    sub_item: str | None = None
    project: str | None = None
    tag: str | None = None         # "principle" | "tension"
    status: RecordStatus = RecordStatus.ACTIVE
    confirmed: bool = False
    context: str | None = None
    not_applicable: str | None = None
    terms: tuple[str, ...] = ()
    derived_from: tuple[str, ...] = ()
    supersedes: str | None = None
    valid_from: str | None = None
    valid_to: str | None = None
    template_version: str | None = None
    model: str | None = None
    persona_id: str = DEFAULT_PERSONA


@dataclass(frozen=True)
class Record:
    type: RecordType
    content: str
    drawer: str
    block: str
    sources: tuple[SourceRef, ...]
    quotes: tuple[str, ...]
    sub_item: str | None
    project: str | None
    tag: str | None
    status: RecordStatus
    confirmed: bool
    context: str | None
    not_applicable: str | None
    terms: tuple[str, ...]
    derived_from: tuple[str, ...]
    supersedes: str | None
    valid_from: str | None
    valid_to: str | None
    template_version: str | None
    model: str | None
    id: str
    seq: int
    version: int
    created_at: str
    updated_at: str
    persona_id: str = DEFAULT_PERSONA


@dataclass(frozen=True)
class WriteResult:
    record_id: str
    version: int
    created: bool
    duplicate_request: bool


class VersionConflict(Exception):
    def __init__(self, record_id: str, expected: int, actual: int, current: "Record"):
        super().__init__(f"{record_id}: expected {expected}, actual {actual}")
        self.record_id = record_id
        self.expected = expected
        self.actual = actual
        self.current = current


class WriteRejected(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def new_record_id() -> str:
    return "m_" + uuid.uuid4().hex[:12]


_UPDATABLE = frozenset({"content", "context", "not_applicable", "terms", "drawer", "project", "block",
                        "sub_item", "valid_from", "valid_to", "confirmed", "status", "supersedes"})
# 改了这些就要重新过 checks.check（用改后的 Draft）
_CHECK_FIELDS = frozenset({"content", "terms", "context", "drawer", "block", "project", "sub_item",
                           "not_applicable"})


def _terms_to_db(terms: Iterable[str]) -> str:
    return " ".join(t.replace(" ", _NBSP) for t in terms if t)


def _terms_from_db(s: str) -> tuple[str, ...]:
    return tuple(t.replace(_NBSP, " ") for t in s.split(" ") if t)


_REC_COLS = ("id, seq, version, type, tag, content, drawer, project, block, sub_item, status, confirmed, "
             "context, not_applicable, terms, derived_from, supersedes, valid_from, valid_to, "
             "template_version, model, created_at, updated_at, persona_id")


class MemoryStore:
    def __init__(self, conn: sqlite3.Connection, checks=None,
                 on_change: Callable[[], None] = lambda: None):
        self._conn = conn
        self._checks = checks
        self._on_change = on_change

    # ---- 写入路径（第 8.4 节）----

    def create(self, request_id: str, draft: Draft) -> WriteResult:
        with transaction(self._conn):
            dup = self.request_result(request_id)
            if dup is not None:
                return dup
            if self._checks is not None:
                self._checks.check(draft)
                self._checks.check_drawer(draft.drawer, draft.sources)
                self._checks.check_new_sources(draft.sources)
            rid = new_record_id()
            now = now_iso()
            self._conn.execute(
                "INSERT INTO memory_records (id, version, type, tag, content, drawer, project, block, "
                "sub_item, status, confirmed, context, not_applicable, terms, derived_from, supersedes, "
                "valid_from, valid_to, template_version, model, created_at, updated_at, persona_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rid, 1, str(draft.type), draft.tag, draft.content, draft.drawer, draft.project, draft.block,
                 draft.sub_item, str(draft.status), int(draft.confirmed), draft.context, draft.not_applicable,
                 _terms_to_db(draft.terms), json.dumps(list(draft.derived_from)), draft.supersedes,
                 draft.valid_from, draft.valid_to, draft.template_version, draft.model, now, now, draft.persona_id))
            self._write_sources(rid, 0, draft.sources, draft.quotes, draft.status)
            self._event(rid, request_id, "created", None, 1, None)
            enqueue_index(self._conn, "memory", rid)
            self._remember(request_id, rid, 1)
        self._on_change()
        return WriteResult(rid, 1, True, False)

    def update(self, request_id: str, record_id: str, expected_version: int, changes: dict,
               reason: str = "updated") -> WriteResult:
        bad = set(changes) - _UPDATABLE
        if bad:
            raise ValueError(f"unknown change keys: {sorted(bad)}")
        return self._versioned(request_id, record_id, expected_version, reason, changes=changes)

    def set_status(self, request_id: str, record_id: str, expected_version: int, status: RecordStatus,
                   reason: str) -> WriteResult:
        return self._versioned(request_id, record_id, expected_version, reason,
                               changes={"status": status}, event_kind=f"status:{status}")

    def add_source(self, request_id: str, record_id: str, expected_version: int, source: SourceRef,
                   quote: str | None) -> WriteResult:
        return self._versioned(request_id, record_id, expected_version, "source_added",
                               new_source=(source, quote), event_kind="source_added")

    def erase(self, request_id: str, record_id: str, reason: str) -> WriteResult:
        return self._versioned(request_id, record_id, None, reason, erase=True,
                               event_kind=f"status:{RecordStatus.DELETED}")

    def remove_sources(self, request_id: str, record_id: str, ords: Iterable[int], reason: str) -> WriteResult:
        """删掉这些来源行，连同同一个 ord 的引用原文（来源被删时，Task 13）。状态不在这里改。"""
        return self._versioned(request_id, record_id, None, reason, drop_ords=tuple(ords),
                               event_kind="source_removed")

    # ---- 读 ----

    def get(self, record_id: str) -> Record:
        r = self._conn.execute(f"SELECT {_REC_COLS} FROM memory_records WHERE id=?", (record_id,)).fetchone()
        if r is None:
            raise KeyError(record_id)
        return self._row(r)

    def get_many(self, ids: Iterable[str]) -> list[Record]:
        ids = list(ids)
        if not ids:
            return []
        ph = ",".join("?" * len(ids))
        rows = self._conn.execute(f"SELECT {_REC_COLS} FROM memory_records WHERE id IN ({ph})", ids).fetchall()
        by_id = {r[0]: self._row(r) for r in rows}
        return [by_id[i] for i in ids if i in by_id]

    def by_seq(self, seqs: Iterable[int]) -> list[Record]:
        seqs = list(seqs)
        if not seqs:
            return []
        ph = ",".join("?" * len(seqs))
        rows = self._conn.execute(f"SELECT {_REC_COLS} FROM memory_records WHERE seq IN ({ph})", seqs).fetchall()
        by_seq = {r[1]: self._row(r) for r in rows}
        return [by_seq[s] for s in seqs if s in by_seq]

    def find(self, *, drawers: Iterable[str], statuses: Iterable[RecordStatus] = (RecordStatus.ACTIVE,),
             block: str | None = None, today: str | None = None,
             personas: Sequence[str] = (DEFAULT_PERSONA,)) -> list[Record]:
        from datetime import datetime, timezone
        if today is None:
            today = datetime.now(timezone.utc).date().isoformat()
        drawers = list(drawers)
        statuses = [str(s) for s in statuses]
        personas = list(personas)
        if not drawers or not statuses or not personas:
            return []
        clauses = [f"drawer IN ({','.join('?' * len(drawers))})",
                   f"status IN ({','.join('?' * len(statuses))})",
                   f"persona_id IN ({','.join('?' * len(personas))})"]
        params: list = [*drawers, *statuses, *personas]
        if block is not None:
            clauses.append("block=?")
            params.append(block)
        sql = (f"SELECT {_REC_COLS} FROM memory_records WHERE " + " AND ".join(clauses) +
               " ORDER BY updated_at DESC, seq DESC")
        out = []
        for r in self._conn.execute(sql, params).fetchall():
            rec = self._row(r)
            if rec.valid_to is not None and rec.valid_to[:10] < today:
                continue
            out.append(rec)
        return out

    def scan_contains(self, needle: str, drawers: Iterable[str],
                      statuses: Iterable[RecordStatus],
                      personas: Sequence[str] = (DEFAULT_PERSONA,)) -> list[Record]:
        drawers = list(drawers)
        statuses = [str(s) for s in statuses]
        personas = list(personas)
        if not drawers or not statuses or not personas:
            return []
        sql = (f"SELECT {_REC_COLS} FROM memory_records WHERE "
               f"drawer IN ({','.join('?' * len(drawers))}) AND "
               f"status IN ({','.join('?' * len(statuses))}) AND "
               f"persona_id IN ({','.join('?' * len(personas))}) AND "
               "(instr(content, ?) > 0 OR instr(terms, ?) > 0) ORDER BY updated_at DESC, seq DESC")
        params = [*drawers, *statuses, *personas, needle, needle]
        return [self._row(r) for r in self._conn.execute(sql, params).fetchall()]

    def current_of(self, record_id: str) -> Record:
        seen = set()
        rec = self.get(record_id)
        while True:
            nxt = self._conn.execute("SELECT id FROM memory_records WHERE supersedes=?", (rec.id,)).fetchone()
            if nxt is None or nxt[0] in seen:
                return rec
            seen.add(rec.id)
            rec = self.get(nxt[0])

    def citing_entry(self, entry_id: int) -> list[str]:
        rows = self._conn.execute(
            "SELECT r.id FROM memory_records r WHERE EXISTS (SELECT 1 FROM memory_sources s "
            "WHERE s.record_id=r.id AND (s.entry_id=? OR s.confirm_entry_id=?)) ORDER BY r.seq",
            (entry_id, entry_id)).fetchall()
        return [r[0] for r in rows]

    def citing_material(self, material_id: str) -> list[str]:
        rows = self._conn.execute(
            "SELECT r.id FROM memory_records r WHERE EXISTS (SELECT 1 FROM memory_sources s "
            "WHERE s.record_id=r.id AND s.material_id=?) ORDER BY r.seq", (material_id,)).fetchall()
        return [r[0] for r in rows]

    def events(self, record_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT kind, from_version, to_version, reason, at FROM memory_events WHERE record_id=? "
            "ORDER BY id", (record_id,)).fetchall()
        return [{"kind": r[0], "from_version": r[1], "to_version": r[2], "reason": r[3], "at": r[4]}
                for r in rows]


    # ---- 私有 ----

    def request_result(self, request_id: str) -> WriteResult | None:
        r = self._conn.execute("SELECT record_id, version FROM memory_requests WHERE request_id=?",
                               (request_id,)).fetchone()
        if r is None:
            return None
        return WriteResult(r[0], r[1], False, True)

    def _remember(self, request_id: str, record_id: str, version: int) -> None:
        self._conn.execute(
            "INSERT INTO memory_requests (request_id, record_id, version, at) VALUES (?,?,?,?)",
            (request_id, record_id, version, now_iso()))

    def _event(self, record_id: str, request_id: str, kind: str, from_v: int | None, to_v: int,
               reason: str | None) -> None:
        self._conn.execute(
            "INSERT INTO memory_events (record_id, request_id, kind, from_version, to_version, reason, at) "
            "VALUES (?,?,?,?,?,?,?)", (record_id, request_id, kind, from_v, to_v, reason, now_iso()))

    def _versioned(self, request_id: str, record_id: str, expected_version: int | None, reason: str, *,
                   changes: dict | None = None, new_source=None, erase: bool = False,
                   drop_ords: tuple[int, ...] | None = None, event_kind: str = "updated") -> WriteResult:
        with transaction(self._conn):
            dup = self.request_result(request_id)
            if dup is not None:
                return dup
            r = self._conn.execute(f"SELECT {_REC_COLS} FROM memory_records WHERE id=?",
                                   (record_id,)).fetchone()
            if r is None:
                raise KeyError(record_id)
            current = self._row(r)
            if expected_version is not None and current.version != expected_version:
                raise VersionConflict(record_id, expected_version, current.version, current)
            new_version = current.version + 1
            now = now_iso()
            if erase:
                self._conn.execute(
                    "UPDATE memory_records SET version=?, content='', terms='', context=NULL, "
                    "not_applicable=NULL, status=?, updated_at=? WHERE id=?",
                    (new_version, str(RecordStatus.DELETED), now, record_id))
                self._conn.execute("DELETE FROM memory_sources WHERE record_id=?", (record_id,))
                self._conn.execute("DELETE FROM memory_quotes WHERE record_id=?", (record_id,))
            elif drop_ords is not None:
                for o in drop_ords:
                    self._conn.execute("DELETE FROM memory_sources WHERE record_id=? AND ord=?", (record_id, o))
                    self._conn.execute("DELETE FROM memory_quotes WHERE record_id=? AND ord=?", (record_id, o))
                self._conn.execute("UPDATE memory_records SET version=?, updated_at=? WHERE id=?",
                                   (new_version, now, record_id))
            elif new_source is not None:
                src, quote = new_source
                if self._checks is not None:
                    self._checks.check_new_sources([src])
                    self._checks.check_drawer(current.drawer, [src])
                    self._checks.check_draft_text(replace(
                        self._draft_after(current, {}), sources=(*current.sources, src),
                        quotes=(*current.quotes, quote) if quote is not None else current.quotes,
                    ))
                next_ord = (self._conn.execute(
                    "SELECT COALESCE(MAX(ord), -1) FROM memory_sources WHERE record_id=?",
                    (record_id,)).fetchone()[0]) + 1
                self._write_sources(record_id, next_ord, (src,), (quote,) if quote is not None else (),
                                    current.status)
                self._conn.execute("UPDATE memory_records SET version=?, updated_at=? WHERE id=?",
                                   (new_version, now, record_id))
            else:
                assert changes is not None
                merged = dict(changes)
                if self._checks is not None and _CHECK_FIELDS & set(merged):
                    self._checks.check(self._draft_after(current, merged))
                    if merged.get("drawer") == "both":
                        self._checks.check_drawer("both", current.sources)
                sets, params = ["version=?", "updated_at=?"], [new_version, now]
                for k, v in merged.items():
                    if k == "terms":
                        sets.append("terms=?"); params.append(_terms_to_db(v))
                    elif k == "status":
                        sets.append("status=?"); params.append(str(v))
                    elif k == "confirmed":
                        sets.append("confirmed=?"); params.append(int(v))
                    else:
                        sets.append(f"{k}=?"); params.append(v)
                params.append(record_id)
                self._conn.execute(f"UPDATE memory_records SET {', '.join(sets)} WHERE id=?", params)
            self._event(record_id, request_id, event_kind, current.version, new_version, reason)
            enqueue_index(self._conn, "memory", record_id)
            self._remember(request_id, record_id, new_version)
        self._on_change()
        return WriteResult(record_id, new_version, False, False)

    def _draft_after(self, current: Record, changes: dict) -> Draft:
        """把 changes 并到当前记录上，拼一个 Draft 给 checks.check（只看检查关心的字段）。"""
        return Draft(
            type=current.type,
            content=changes.get("content", current.content),
            drawer=changes.get("drawer", current.drawer),
            block=changes.get("block", current.block),
            sources=current.sources,
            quotes=current.quotes,
            sub_item=changes.get("sub_item", current.sub_item),
            project=changes.get("project", current.project),
            tag=current.tag,
            status=current.status,
            confirmed=current.confirmed,
            context=changes.get("context", current.context),
            not_applicable=changes.get("not_applicable", current.not_applicable),
            terms=tuple(changes.get("terms", current.terms)),
            derived_from=current.derived_from,
            supersedes=changes.get("supersedes", current.supersedes),
            valid_from=changes.get("valid_from", current.valid_from),
            valid_to=changes.get("valid_to", current.valid_to),
            persona_id=current.persona_id)

    def _write_sources(self, record_id: str, start_ord: int, sources: Sequence[SourceRef],
                       quotes: Sequence[str], status: RecordStatus) -> None:
        for i, src in enumerate(sources):
            ordv = start_ord + i
            self._conn.execute(
                "INSERT INTO memory_sources (record_id, ord, kind, role, entry_id, confirm_entry_id, "
                "material_id, chunk_id, chunk_loc, fingerprint, char_start, char_end) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (record_id, ordv, src.kind, str(src.role), src.entry_id, src.confirm_entry_id,
                 src.material_id, src.chunk_id, src.chunk_loc, src.fingerprint, src.char_start, src.char_end))
            if status in SEARCHABLE and i < len(quotes) and quotes[i] is not None:
                q = quotes[i]
                truncated = len(q) > QUOTE_MAX
                self._conn.execute(
                    "INSERT INTO memory_quotes (record_id, ord, text, truncated) VALUES (?,?,?,?)",
                    (record_id, ordv, q[:QUOTE_MAX], int(truncated)))

    def _row(self, r: tuple) -> Record:
        rid = r[0]
        src_rows = self._conn.execute(
            "SELECT kind, role, char_start, char_end, entry_id, confirm_entry_id, material_id, chunk_id, "
            "chunk_loc, fingerprint FROM memory_sources WHERE record_id=? ORDER BY ord", (rid,)).fetchall()
        sources = tuple(
            SourceRef(kind=s[0], role=SourceRole(s[1]), char_start=s[2], char_end=s[3], entry_id=s[4],
                      confirm_entry_id=s[5], material_id=s[6], chunk_id=s[7], chunk_loc=s[8], fingerprint=s[9])
            for s in src_rows)
        q_rows = self._conn.execute(
            "SELECT text FROM memory_quotes WHERE record_id=? ORDER BY ord", (rid,)).fetchall()
        quotes = tuple(q[0] for q in q_rows)
        return Record(
            id=r[0], seq=r[1], version=r[2], type=RecordType(r[3]), tag=r[4], content=r[5], drawer=r[6],
            project=r[7], block=r[8], sub_item=r[9], status=RecordStatus(r[10]), confirmed=bool(r[11]),
            context=r[12], not_applicable=r[13], terms=_terms_from_db(r[14]),
            derived_from=tuple(json.loads(r[15])), supersedes=r[16], valid_from=r[17], valid_to=r[18],
            template_version=r[19], model=r[20], created_at=r[21], updated_at=r[22],
            persona_id=r[23], sources=sources, quotes=quotes)
