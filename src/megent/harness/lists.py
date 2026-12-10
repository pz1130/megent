"""编了号给你看的清单（"参考了哪些""看笔记""我的习惯""我的定时任务"、错过通知）：你说"第 N 条……"时按它找。

不放进阶段 1 的 summaries：阶段 1 的"第 N 条不对""忘掉第 N 条"按 summaries 最新一行找，混进来会找错。
"""
from __future__ import annotations

import json
import sqlite3

from megent.db import now_iso, transaction


class NumberedLists:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def save(self, kind: str, ref: str | None, items: list[str]) -> None:
        """items 按编号顺序（"memory:<id>"、"habit:<id>"、"note:<id>"、"schedule:<id>"）。调用方开了事务就并进去。"""
        with transaction(self._conn):
            self._conn.execute(
                "INSERT INTO numbered_lists (kind, ref, items, created_at) VALUES (?,?,?,?)",
                (kind, ref, json.dumps([[n, item] for n, item in enumerate(items, 1)], ensure_ascii=False),
                 now_iso()))

    def resolve(self, kind: str, n: int, ref: str | None = None) -> str | None:
        """同一种清单取最新的一份（给了 ref 就只看这个 ref 的），找第 n 条。"""
        if ref is None:
            row = self._conn.execute("SELECT items FROM numbered_lists WHERE kind=? ORDER BY id DESC LIMIT 1",
                                     (kind,)).fetchone()
        else:
            row = self._conn.execute("SELECT items FROM numbered_lists WHERE kind=? AND ref=? "
                                     "ORDER BY id DESC LIMIT 1", (kind, ref)).fetchone()
        if row is None:
            return None
        return next((item for num, item in json.loads(row[0]) if num == n), None)

    def resolve_newest(self, kinds: tuple[str, ...], n: int) -> str | None:
        """Use only the newest list in the supplied set of kinds."""
        if not kinds:
            return None
        placeholders = ",".join("?" for _ in kinds)
        row = self._conn.execute(
            f"SELECT items FROM numbered_lists WHERE kind IN ({placeholders}) ORDER BY id DESC LIMIT 1",
            kinds).fetchone()
        if row is None:
            return None
        return next((item for num, item in json.loads(row[0]) if num == n), None)

    def latest_kind(self) -> str | None:
        """最近给你看的是哪一种清单。"""
        row = self._conn.execute("SELECT kind FROM numbered_lists ORDER BY id DESC LIMIT 1").fetchone()
        return row[0] if row is not None else None
