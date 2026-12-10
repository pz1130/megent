"""对话历史的全文检索，按抽屉隔开（第 8.3、8.5、8.8 节）。

只索引你的消息、模型输出、工具结果、压缩记录；思考块、已删除的不进。查询按任务的抽屉过滤，
"复制我"、通读的会话不进任务的检索。不支持单字查询（第 8.8 节）。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from megent.history.store import Entry, EntryKind, _COLS, _row_to_entry
from megent.notes.render import without_recalled_notes
from megent.personas import DEFAULT_PERSONA
from megent.search.fts import FtsTable
from megent.search.tokenize import build_match

SEARCHABLE_KINDS = (EntryKind.USER_MESSAGE, EntryKind.MODEL_TEXT, EntryKind.TOOL_RESULT, EntryKind.COMPACTION)

_SNIPPET_MAX = 300


def entry_search_text(entry: Entry) -> str | None:
    """索引用的文字；不在 SEARCHABLE_KINDS 或已删除的返回 None。"""
    if entry.deleted or entry.kind not in SEARCHABLE_KINDS:
        return None
    c = entry.content
    if entry.kind is EntryKind.TOOL_RESULT:
        return without_recalled_notes(c).get("output")
    if entry.kind is EntryKind.COMPACTION:
        return c.get("summary")
    return c.get("text")


@dataclass(frozen=True)
class HistoryHit:
    entry_id: int
    session_id: str
    task_id: str
    kind: str
    text: str
    created_at: str
    score: float


class HistorySearch:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._fts = FtsTable(conn, "history_fts", ("body",))

    def search(self, queries: list[str], drawer: str, *, since: str | None = None, until: str | None = None,
               limit: int = 20, persona: str = DEFAULT_PERSONA) -> list[HistoryHit]:
        match = build_match(queries)
        if match is None:
            return []
        candidates = self._fts.search(match, limit * 5)
        if not candidates:
            return []
        order = {rowid: i for i, (rowid, _) in enumerate(candidates)}
        scores = {rowid: score for rowid, score in candidates}
        ids = list(order)
        ph = ",".join("?" * len(ids))
        rows = self._conn.execute(
            f"""SELECT e.id, e.session_id, s.task_id, e.kind, e.created_at FROM entries e
                JOIN sessions s ON s.id = e.session_id JOIN tasks t ON t.id = s.task_id
               WHERE e.id IN ({ph}) AND e.deleted = 0 AND s.kind = 'task' AND t.drawer = ? AND t.persona_id = ?""",
            (*ids, drawer, persona)).fetchall()
        hits: list[HistoryHit] = []
        for eid, sid, tid, kind, created_at in rows:
            if since is not None and created_at[:10] < since:
                continue
            if until is not None and created_at[:10] > until:
                continue
            text = entry_search_text(self._entry(eid)) or ""
            hits.append(HistoryHit(eid, sid, tid, kind, text[:_SNIPPET_MAX], created_at, scores[eid]))
        hits.sort(key=lambda h: order[h.entry_id])
        return hits[:limit]

    def _entry(self, entry_id: int) -> Entry:
        r = self._conn.execute(f"SELECT {_COLS} FROM entries WHERE id = ?", (entry_id,)).fetchone()
        return _row_to_entry(r)

    def entry_drawer(self, entry_id: int) -> str | None:
        r = self._conn.execute(
            """SELECT t.drawer, s.kind FROM entries e
               JOIN sessions s ON s.id = e.session_id JOIN tasks t ON t.id = s.task_id
              WHERE e.id = ?""", (entry_id,)).fetchone()
        if r is None or r[1] != "task":
            return None
        return r[0]

    def entry_persona(self, entry_id: int) -> str | None:
        r = self._conn.execute(
            """SELECT t.persona_id, s.kind FROM entries e
               JOIN sessions s ON s.id = e.session_id JOIN tasks t ON t.id = s.task_id
              WHERE e.id = ?""", (entry_id,)).fetchone()
        if r is None or r[1] != "task":
            return None
        return r[0]

    def neighbours(self, entry_id: int, before: int, after: int) -> list[Entry]:
        r = self._conn.execute("SELECT session_id FROM entries WHERE id=?", (entry_id,)).fetchone()
        if r is None:
            return []
        sid = r[0]
        rows = self._conn.execute(
            "SELECT id FROM entries WHERE session_id=? AND id<=? ORDER BY id DESC LIMIT ?",
            (sid, entry_id, before + 1)).fetchall()
        before_ids = [x[0] for x in rows]
        rows = self._conn.execute(
            "SELECT id FROM entries WHERE session_id=? AND id>? ORDER BY id LIMIT ?",
            (sid, entry_id, after)).fetchall()
        after_ids = [x[0] for x in rows]
        all_ids = sorted(set(before_ids) | set(after_ids))
        return [self._entry(i) for i in all_ids]
