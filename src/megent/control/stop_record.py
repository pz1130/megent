""""停"先落库、再清理（第 3.1、7.9 节）。

record_stop 把要停的任务转成 CANCELLED、租约作废，并记下一条停止请求；杀进程、停容器、
作废卡片、说"已全部停下"由 StopController（Task 23）接着做，做完才 finish_stop。
中途崩溃时 finished_at 为空，重启后 resume_unfinished 补做。
"""
from __future__ import annotations

import json
import sqlite3

from megent.db import now_iso, transaction
from megent.harness.approvals import void_open_actions_in_txn
from megent.tasks.store import TaskState, TaskStore


def record_stop(tasks: TaskStore, via: str, feishu_ms: int | None = None, *, task_id: str | None = None) -> int:
    """同步。调用方已经开了事务就并进去。返回停止请求的编号。"""
    conn = tasks.conn
    with transaction(conn):
        ids = [t.id for t in tasks.active() if task_id is None or t.id == task_id]
        voided_cards, voided_actions = void_open_actions_in_txn(conn, task_id)
        if task_id is not None:
            via, feishu_ms = f"single:{via}", None
        cur = conn.execute(
            "INSERT INTO stop_requests (via, task_ids, feishu_sent_ms, requested_at, voided_cards, voided_actions)"
            " VALUES (?,?,?,?,?,?)",
            (via, json.dumps(ids), feishu_ms, now_iso(), json.dumps(voided_cards), voided_actions),
        )
        rid = cur.lastrowid
        for tid in ids:
            tasks.invalidate(tid)
            tasks.transition(tid, TaskState.CANCELLED, f"stop via {via}")
    return rid


def latest_feishu_stop_ms(conn: sqlite3.Connection) -> int | None:
    """只有飞书来的"停"有这个值；只拿来和飞书消息的 create_time 比，从不和本机时钟比。"""
    return conn.execute("SELECT MAX(feishu_sent_ms) FROM stop_requests").fetchone()[0]


def stop_targets(conn: sqlite3.Connection, request_id: int) -> list[str]:
    r = conn.execute("SELECT task_ids FROM stop_requests WHERE id=?", (request_id,)).fetchone()
    if r is None:
        raise KeyError(request_id)
    return json.loads(r[0])


def unfinished_stops(conn: sqlite3.Connection) -> list[int]:
    return [r[0] for r in conn.execute("SELECT id FROM stop_requests WHERE finished_at IS NULL ORDER BY id")]


def finish_stop(conn: sqlite3.Connection, request_id: int) -> None:
    with transaction(conn):
        conn.execute("UPDATE stop_requests SET finished_at=? WHERE id=?", (now_iso(), request_id))
