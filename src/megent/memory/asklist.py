"""待问清单（第 8.9 节；附录 B 0014_ask_items.sql）和挑题（第 5.3、5.4 节；附录 B 0020_questions.sql）。

提取时拿不准的（猜的、有争议的、说的和做的对不上）放进来，"复制我"从这里挑题问你。
同一条记录、同一种来路已有 open 的就不重复加。
`AskPicker` 按"这块还空多少 × 最近活儿里这个抽屉占多少 + 来路加分"排序，记下问过的问题，
处理"跳过"（永不再问）和"以后再问"（LATER_DAYS 天后再问）。
"""
from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json

from megent.db import now_iso, transaction
from megent.i18n import t
from megent.memory.blocks import BLOCKS, BOTH_OK_BLOCKS, PRIVATE_BLOCKS
from megent.memory.store import SEARCHABLE, MemoryStore, RecordStatus, SourceRole
from megent.personas import DEFAULT_PERSONA
from megent.search.fts import FtsTable
from megent.search.tokenize import build_match


@dataclass(frozen=True)
class AskItem:
    id: str
    block: str
    sub_item: str | None
    drawer: str
    origin: str
    record_id: str | None
    related_ids: tuple[str, ...]
    seed: str
    status: str
    ask_after: str | None
    created_at: str
    persona_id: str = DEFAULT_PERSONA


def new_ask_id() -> str:
    return "q_" + uuid.uuid4().hex[:12]


_COLS = ("id, block, sub_item, drawer, origin, record_id, related_ids, seed, status, ask_after, created_at, persona_id")


def _row(r: tuple) -> AskItem:
    return AskItem(id=r[0], block=r[1], sub_item=r[2], drawer=r[3], origin=r[4], record_id=r[5],
                   related_ids=tuple(json.loads(r[6])), seed=r[7], status=r[8], ask_after=r[9],
                   created_at=r[10], persona_id=r[11])


class AskList:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def add(self, *, block: str, drawer: str, origin: str, seed: str, sub_item: str | None = None,
            record_id: str | None = None, related_ids: Iterable[str] = (),
            persona: str = DEFAULT_PERSONA) -> str:
        with transaction(self._conn):
            if record_id is not None:
                existing = self._conn.execute(
                    "SELECT id FROM ask_items WHERE record_id=? AND origin=? AND persona_id=? AND status='open'",
                    (record_id, origin, persona)).fetchone()
                if existing:
                    return existing[0]
            aid = new_ask_id()
            now = now_iso()
            self._conn.execute(
                "INSERT INTO ask_items (id, block, sub_item, drawer, origin, record_id, related_ids, seed, "
                "status, ask_after, created_at, updated_at, persona_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (aid, block, sub_item, drawer, origin, record_id, json.dumps(list(related_ids)), seed,
                 "open", None, now, now, persona))
        return aid

    def get(self, ask_id: str) -> AskItem:
        r = self._conn.execute(f"SELECT {_COLS} FROM ask_items WHERE id=?", (ask_id,)).fetchone()
        if r is None:
            raise KeyError(ask_id)
        return _row(r)

    def set_status(self, ask_id: str, status: str, ask_after: str | None = None) -> None:
        self._conn.execute("UPDATE ask_items SET status=?, ask_after=?, updated_at=? WHERE id=?",
                           (status, ask_after, now_iso(), ask_id))

    def open_items(self, *, persona: str = DEFAULT_PERSONA) -> list[AskItem]:
        rows = self._conn.execute(
            f"SELECT {_COLS} FROM ask_items WHERE persona_id=? AND status='open' ORDER BY created_at, id",
            (persona,)).fetchall()
        return [_row(r) for r in rows]

    def answer_guesses(self, record_id: str) -> None:
        self._conn.execute(
            "UPDATE ask_items SET status='answered', ask_after=NULL, updated_at=? "
            "WHERE record_id=? AND origin='guess' AND status IN ('open','asked')",
            (now_iso(), record_id))

    def latest_for_record(self, record_id: str, origin: str) -> str | None:
        row = self._conn.execute(
            "SELECT id FROM ask_items WHERE record_id=? AND origin=? AND status IN ('open','asked','later') "
            "ORDER BY created_at DESC, id DESC LIMIT 1", (record_id, origin)).fetchone()
        return row[0] if row else None

    def void_for_record(self, record_id: str) -> int:
        cur = self._conn.execute(
            "UPDATE ask_items SET status='void', updated_at=? WHERE record_id=? AND status IN "
            "('open','asked','later')", (now_iso(), record_id))
        return cur.rowcount

    def scrub_record(self, record_id: str) -> None:
        self._conn.execute(
            "UPDATE ask_items SET status='void', seed='', ask_after=NULL, updated_at=? "
            "WHERE record_id=? OR EXISTS (SELECT 1 FROM json_each(ask_items.related_ids) WHERE value=?)",
            (now_iso(), record_id, record_id))


# ---- 挑题和问过的问题（Task 24）----

LATER_DAYS = 14
RECENT_DAYS = 14
ORIGIN_BONUS = {"disputed": 0.5, "said_vs_did": 0.5, "wrong": 0.4, "stuck": 0.3, "guess": 0.2,
                "unexplained": 0.2, "empty": 0.0}
QUESTION_STATUSES = ("answered", "skipped", "later")
_ALL_DRAWERS = ("work", "personal", "both")
# 这些状态的待问说明这个小项已经有人管着（或你不想答），ensure_empty_items 不再补。
_HELD_STATUSES = ("open", "asked", "later", "skipped")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    """和 now_iso() 同一种写法，好按字符串比较。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def new_question_id() -> str:
    return "qq_" + uuid.uuid4().hex[:8]


def empty_item_drawer(block: str) -> str:
    if block in BOTH_OK_BLOCKS:
        return "both"
    if block in PRIVATE_BLOCKS:
        return "personal"
    return "work"


@dataclass(frozen=True)
class Question:
    id: str
    ask_item_id: str
    session_id: str
    entry_id: int
    text: str
    status: str
    asked_at: str


_Q_COLS = "id, ask_item_id, session_id, entry_id, text, status, asked_at"


def _qrow(r: tuple) -> Question:
    return Question(id=r[0], ask_item_id=r[1], session_id=r[2], entry_id=r[3], text=r[4], status=r[5],
                    asked_at=r[6])


class AskPicker:
    def __init__(self, conn: sqlite3.Connection, memory: MemoryStore, asklist: AskList,
                 clock: Callable[[], datetime] = utcnow) -> None:
        self._conn = conn
        self._memory = memory
        self._asklist = asklist
        self._clock = clock
        self._fts = FtsTable(conn, "question_fts")

    # ---- 打分 ----

    def _filled_sub_items(self, block: str, *, persona: str = DEFAULT_PERSONA) -> set[str]:
        today = _iso(self._clock())[:10]
        recs = self._memory.find(drawers=_ALL_DRAWERS, statuses=(RecordStatus.ACTIVE,), block=block, today=today,
                                 personas=[persona])
        return {r.sub_item for r in recs if r.sub_item}

    def emptiness(self, block: str, *, persona: str = DEFAULT_PERSONA) -> float:
        subs = BLOCKS.get(block, ())
        if not subs:
            return 0.0
        filled = self._filled_sub_items(block, persona=persona)
        return sum(1 for s in subs if s not in filled) / len(subs)

    def importance(self, drawer: str, *, persona: str = DEFAULT_PERSONA) -> float:
        cutoff = _iso(self._clock() - timedelta(days=RECENT_DAYS))
        counts = dict(self._conn.execute(
            "SELECT drawer, COUNT(*) FROM tasks WHERE created_at >= ? AND persona_id = ? GROUP BY drawer",
            (cutoff, persona)).fetchall())
        total = sum(counts.values())
        if total == 0:
            return 1.0
        if drawer == "both":
            return 1.0 + max(counts.get("work", 0), counts.get("personal", 0)) / total
        return 1.0 + counts.get(drawer, 0) / total

    def score(self, item: AskItem) -> float:
        return (self.emptiness(item.block, persona=item.persona_id)
                * self.importance(item.drawer, persona=item.persona_id)
                + ORIGIN_BONUS.get(item.origin, 0.0))

    # ---- 能问哪些 ----

    def _life_started(self, *, persona: str = DEFAULT_PERSONA) -> bool:
        """life 块里已经有一条还在用的记录，而且它的来源有你本人的消息（第 5.4 节）。"""
        ph = ",".join("?" * len(SEARCHABLE))
        row = self._conn.execute(
            f"SELECT 1 FROM memory_records r JOIN memory_sources s ON s.record_id = r.id "
            f"WHERE r.persona_id = ? AND r.block IN ({','.join('?' * len(PRIVATE_BLOCKS))}) AND r.status IN ({ph}) "
            f"AND s.role = ? LIMIT 1",
            (persona, *sorted(PRIVATE_BLOCKS), *(str(x) for x in SEARCHABLE), str(SourceRole.USER))).fetchone()
        return row is not None

    def candidates(self, *, persona: str = DEFAULT_PERSONA) -> list[AskItem]:
        now = _iso(self._clock())
        rows = self._conn.execute(
            f"SELECT {_COLS} FROM ask_items WHERE persona_id=? AND (status='open' "
            "OR (status='later' AND (ask_after IS NULL OR ask_after <= ?))) ORDER BY created_at, rowid",
            (persona, now)).fetchall()
        items = [_row(r) for r in rows]
        if any(i.block in PRIVATE_BLOCKS for i in items) and not self._life_started(persona=persona):
            items = [i for i in items if i.block not in PRIVATE_BLOCKS]
        empt: dict[str, float] = {}
        imp: dict[str, float] = {}

        def _score(i: AskItem) -> float:
            if i.block not in empt:
                empt[i.block] = self.emptiness(i.block, persona=persona)
            if i.drawer not in imp:
                imp[i.drawer] = self.importance(i.drawer, persona=persona)
            return empt[i.block] * imp[i.drawer] + ORIGIN_BONUS.get(i.origin, 0.0)

        scored = [(_score(i), n, i) for n, i in enumerate(items)]
        scored.sort(key=lambda x: (-x[0], x[1]))     # 同分：先建的在前
        return [i for _, _, i in scored]

    def ensure_empty_items(self, *, persona: str = DEFAULT_PERSONA) -> int:
        added = 0
        with transaction(self._conn):
            held = {r[0] for r in self._conn.execute(
                f"SELECT DISTINCT sub_item FROM ask_items WHERE persona_id=? AND sub_item IS NOT NULL AND "
                f"(status IN ({','.join('?' * len(_HELD_STATUSES))}) "
                f"OR (origin='empty' AND status != 'void'))", (persona, *_HELD_STATUSES)).fetchall()}
            for block, subs in BLOCKS.items():
                filled = self._filled_sub_items(block, persona=persona)
                for sub in subs:
                    if sub in filled or sub in held:
                        continue
                    self._asklist.add(block=block, drawer=empty_item_drawer(block), origin="empty",
                                      seed=f"{t(f'sub.{sub}', lang='zh-Hans')}：还不知道", sub_item=sub,
                                      persona=persona)
                    added += 1
        return added

    # ---- 问过的问题 ----

    def record_question(self, ask_item_id: str, session_id: str, entry_id: int, text: str, *,
                        record_ids: tuple[str, ...] = (), material_ids: tuple[str, ...] = (),
                        question_ids: tuple[str, ...] = (), outgoing_id: int | None = None) -> str:
        qid = new_question_id()
        with transaction(self._conn):
            self._conn.execute(
                f"INSERT INTO questions ({_Q_COLS}, record_ids, material_ids, question_ids, outgoing_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (qid, ask_item_id, session_id, entry_id, text, "asked", _iso(self._clock()),
                 json.dumps(record_ids), json.dumps(material_ids), json.dumps(question_ids), outgoing_id))
            rowid = self._conn.execute("INSERT INTO question_fts_map (question_id) VALUES (?)",
                                       (qid,)).lastrowid
            self._fts.upsert(rowid, text)
            self._asklist.set_status(ask_item_id, "asked")
        return qid

    def answer(self, question_id: str, status: str) -> None:
        if status not in QUESTION_STATUSES:
            raise ValueError(f"bad question status: {status}")
        now = self._clock()
        with transaction(self._conn):
            q = self.get_question(question_id)
            if not q.text:
                return
            self._conn.execute("UPDATE questions SET status=?, answered_at=? WHERE id=?",
                               (status, _iso(now), question_id))
            ask_after = _iso(now + timedelta(days=LATER_DAYS)) if status == "later" else None
            self._asklist.set_status(q.ask_item_id, status, ask_after)

    def similar_questions(self, text: str, limit: int = 5, *, persona: str = DEFAULT_PERSONA) -> list[Question]:
        match = build_match([text])
        if match is None or limit <= 0:
            return []
        hits = self._fts.search(match, max(limit * 5, 50))
        if not hits:
            return []
        rowids = [r for r, _ in hits]
        ph = ",".join("?" * len(rowids))
        rows = self._conn.execute(
            f"SELECT m.rowid, {', '.join('q.' + c.strip() for c in _Q_COLS.split(','))} "
            f"FROM question_fts_map m JOIN questions q ON q.id = m.question_id "
            f"JOIN ask_items a ON a.id = q.ask_item_id "
            f"WHERE m.rowid IN ({ph}) AND a.persona_id = ? "
            f"AND q.status IN ({','.join('?' * len(QUESTION_STATUSES))})",
            (*rowids, persona, *QUESTION_STATUSES)).fetchall()
        by_rowid = {r[0]: _qrow(r[1:]) for r in rows}
        return [by_rowid[r] for r in rowids if r in by_rowid][:limit]

    def get_question(self, question_id: str) -> Question:
        r = self._conn.execute(f"SELECT {_Q_COLS} FROM questions WHERE id=?", (question_id,)).fetchone()
        if r is None:
            raise KeyError(question_id)
        return _qrow(r)
