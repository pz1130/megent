"""FTS5 虚表的薄封装：建索引用 `index_text` 过一遍 bigram，查询算 bm25 相关度。

表是 contentless（`content=''`, `contentless_delete=1`），所以更新是"先删后插"，
删除用 rowid。表名、列名都是代码写死的，从不来自外部输入，故可安全拼进 SQL。
"""
from __future__ import annotations

import sqlite3

from .tokenize import index_text


class FtsTable:
    def __init__(self, conn: sqlite3.Connection, name: str, columns: tuple[str, ...] = ("body",)) -> None:
        self._conn = conn
        self._name = name
        self._columns = columns

    def upsert(self, rowid: int, *texts: str) -> None:
        """每列文本过一遍 `index_text`，然后对该 rowid 先删后插。"""
        self.delete(rowid)
        cols = ", ".join(self._columns)
        placeholders = ", ".join("?" for _ in self._columns)
        indexed = [index_text(t) for t in texts]
        self._conn.execute(
            f"INSERT INTO {self._name}(rowid, {cols}) VALUES (?, {placeholders})",
            (rowid, *indexed),
        )

    def delete(self, rowid: int) -> None:
        self._conn.execute(f"DELETE FROM {self._name} WHERE rowid = ?", (rowid,))

    def search(self, match: str, limit: int, weights: tuple[float, ...] | None = None) -> list[tuple[int, float]]:
        """返回 [(rowid, score), ...]，score = -bm25，越大越相关，按 score 降序。"""
        if weights is None:
            sql = (
                f"SELECT rowid, -bm25({self._name}) AS s FROM {self._name} "
                f"WHERE {self._name} MATCH ? ORDER BY s DESC LIMIT ?"
            )
            params: tuple = (match, limit)
        else:
            weight_placeholders = ", ".join("?" for _ in weights)
            sql = (
                f"SELECT rowid, -bm25({self._name}, {weight_placeholders}) AS s FROM {self._name} "
                f"WHERE {self._name} MATCH ? ORDER BY s DESC LIMIT ?"
            )
            params = (*weights, match, limit)
        return [(int(r), float(s)) for r, s in self._conn.execute(sql, params).fetchall()]

    def clear(self) -> None:
        self._conn.execute(f"DELETE FROM {self._name}")
