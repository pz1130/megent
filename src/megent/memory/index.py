"""索引待办与索引工作者（第 8.4、8.8 节）。

写入路径只写一行 index_jobs；IndexWorker 异步按 id 顺序消费，对每个对象按它此刻的状态
做一次 upsert 或 delete。全文索引都是派生数据，
rebuild_all 可从权威数据整体重建（Task 14 从快照恢复时用）。
"""
from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable

from megent.db import now_iso, transaction
from megent.search.fts import FtsTable

# 这两个状态集合在这里本地定义，避免和 store.py 循环导入。
_MEMORY_SEARCHABLE = ("active", "guess", "disputed")


def enqueue_index(conn: sqlite3.Connection, target: str, object_id: str) -> None:
    """只写一行 index_jobs。调用方已在事务里就并进去。"""
    conn.execute("INSERT INTO index_jobs (target, object_id, created_at) VALUES (?,?,?)",
                 (target, str(object_id), now_iso()))


class IndexWorker:
    def __init__(self, conn: sqlite3.Connection, *,
                 history_text: Callable[[int], str | None] = lambda eid: None,
                 chunk_text: Callable[[int], str | None] = lambda cid: None) -> None:
        self._conn = conn
        self._history_text = history_text
        self._chunk_text = chunk_text
        self._memory = FtsTable(conn, "memory_fts", ("body", "terms"))

    def _history_fts(self) -> FtsTable | None:
        if self._has_table("history_fts"):
            return FtsTable(self._conn, "history_fts", ("body",))
        return None

    def _material_fts(self) -> FtsTable | None:
        if self._has_table("material_fts"):
            return FtsTable(self._conn, "material_fts", ("body",))
        return None

    def _has_table(self, name: str) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None

    def run_once(self, limit: int = 500) -> int:
        jobs = self._conn.execute(
            "SELECT id, target, object_id FROM index_jobs WHERE done_at IS NULL ORDER BY id LIMIT ?",
            (limit,)).fetchall()
        if not jobs:
            return 0
        # 同一个对象可能有多条待办：只按它此刻的状态做一次。
        latest: dict[tuple[str, str], int] = {}
        for jid, target, object_id in jobs:
            latest[(target, object_id)] = jid
        with transaction(self._conn):
            for (target, object_id), _ in latest.items():
                self._apply(target, object_id)
            ids = [j[0] for j in jobs]
            ph = ",".join("?" * len(ids))
            self._conn.execute(f"UPDATE index_jobs SET done_at=? WHERE id IN ({ph})", (now_iso(), *ids))
        return len(jobs)

    def _apply(self, target: str, object_id: str) -> None:
        if target == "memory":
            self._apply_memory(object_id)
        elif target == "history":
            self._apply_history(int(object_id))
        elif target == "material":
            self._apply_material(int(object_id))
        elif target == "note":
            self._apply_note(int(object_id))

    def _apply_memory(self, record_id: str) -> None:
        r = self._conn.execute(
            "SELECT seq, content, context, terms, status FROM memory_records WHERE id=?",
            (record_id,)).fetchone()
        if r is None:
            return
        seq, content, context, terms, status = r
        if status not in _MEMORY_SEARCHABLE:
            self._memory.delete(seq)
            return
        body = content + " " + (context or "")
        self._memory.upsert(seq, body, terms or "")

    def _apply_history(self, entry_id: int) -> None:
        fts = self._history_fts()
        if fts is None:
            return
        text = self._history_text(entry_id)
        if text is None:
            fts.delete(entry_id)
        else:
            fts.upsert(entry_id, text)

    def _apply_material(self, chunk_id: int) -> None:
        fts = self._material_fts()
        if fts is None:
            return
        active = self._conn.execute(
            "SELECT 1 FROM material_chunks c JOIN materials m ON m.id=c.material_id "
            "WHERE c.id=? AND m.status='active'", (chunk_id,)).fetchone()
        text = self._chunk_text(chunk_id) if active else None
        if text is None:
            fts.delete(chunk_id)
        else:
            fts.upsert(chunk_id, text)

    def _apply_note(self, seq: int) -> None:
        row = self._conn.execute("SELECT topic, content, status FROM work_notes WHERE seq=?", (seq,)).fetchone()
        fts = FtsTable(self._conn, "note_fts", ("topic", "content"))
        if row is None or row[2] != "active":
            fts.delete(seq)
        else:
            fts.upsert(seq, row[0], row[1])

    async def run_forever(self, wakeup: asyncio.Event, poll_s: float = 2.0) -> None:
        while True:
            wakeup.clear()
            while self.run_once() > 0:
                pass
            try:
                await asyncio.wait_for(wakeup.wait(), poll_s)
            except TimeoutError:
                pass

    def rebuild_all(self) -> None:
        self._memory.clear()
        for fts in (self._history_fts(), self._material_fts()):
            if fts is not None:
                fts.clear()
        if self._has_table("note_fts"):
            FtsTable(self._conn, "note_fts", ("topic", "content")).clear()
        with transaction(self._conn):
            if self._has_table("mail_folders"):
                FtsTable(self._conn, "mail_fts", ("subject", "people", "body")).clear()
                self._conn.execute("UPDATE mail_folders SET reindex=1")
            for (rid,) in self._conn.execute("SELECT id FROM memory_records"):
                enqueue_index(self._conn, "memory", rid)
            if self._has_table("entries"):
                for (eid,) in self._conn.execute("SELECT id FROM entries"):
                    enqueue_index(self._conn, "history", str(eid))
            if self._has_table("material_chunks"):
                for (cid,) in self._conn.execute("SELECT id FROM material_chunks"):
                    enqueue_index(self._conn, "material", str(cid))
            if self._has_table("work_notes"):
                for (seq,) in self._conn.execute("SELECT seq FROM work_notes WHERE status='active'"):
                    enqueue_index(self._conn, "note", str(seq))
        while self.run_once() > 0:
            pass
