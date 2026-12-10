"""工具网关的调用记录（tool_calls）和停步检查（设计第 7.5、7.8、7.9 节）。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass

from megent.db import now_iso, transaction
from megent.harness.turns import Parked
from megent.tasks.store import Lease, TaskState, TaskStore


def args_hash(args: dict) -> str:
    raw = json.dumps(args, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


@dataclass(frozen=True)
class CallRecord:
    id: int
    task_id: str
    generation: int
    call_id: str
    tool: str
    args_hash: str
    outcome: str
    exit_code: int | None
    files_changed: list[str]
    produced: bool
    entry_id: int | None
    started_at: str
    ended_at: str
    plan_done: int | None = None


_COLS = ("id, task_id, generation, call_id, tool, args_hash, outcome, exit_code, files_changed, "
         "produced, entry_id, started_at, ended_at, plan_done")


def _row(r) -> CallRecord:
    return CallRecord(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], json.loads(r[8]), bool(r[9]),
                      r[10], r[11], r[12], r[13])


def drop_bg_job_refs(conn: sqlite3.Connection, where: str, params: tuple = ()) -> None:
    """把指向要删的 tool_calls 行（where 选出来的）的 bg_jobs.tool_call_id 置空。"""
    conn.execute(f"UPDATE bg_jobs SET tool_call_id = NULL WHERE tool_call_id IN "
                 f"(SELECT id FROM tool_calls WHERE {where})", params)


class ToolCallLog:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def record(self, task_id: str, generation: int, call_id: str, tool: str, args: dict, outcome: str,
               exit_code: int | None = None, files_changed=(), produced: bool = False,
               entry_id: int | None = None, started_at: str | None = None, plan_done: int | None = None) -> int:
        end = now_iso()
        with transaction(self.conn):
            cur = self.conn.execute(
                "INSERT INTO tool_calls(task_id, generation, call_id, tool, args_hash, outcome, exit_code, "
                "files_changed, produced, entry_id, started_at, ended_at, plan_done) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (task_id, generation, call_id, tool, args_hash(args), outcome, exit_code,
                 json.dumps(list(files_changed), ensure_ascii=False), int(produced), entry_id,
                 started_at or end, end, plan_done))
            return int(cur.lastrowid)

    def reserve(self, task_id: str, generation: int, call_id: str, tool: str, args: dict) -> int:
        """执行之前先占一个编号（outcome = 'running'）：自己一个小事务、立刻提交。处理器执行当中就能用这个编号。"""
        start = now_iso()
        with transaction(self.conn):
            cur = self.conn.execute(
                "INSERT INTO tool_calls(task_id, generation, call_id, tool, args_hash, outcome, "
                "started_at, ended_at) VALUES (?,?,?,?,?,'running',?,?)",
                (task_id, generation, call_id, tool, args_hash(args), start, start))
            return int(cur.lastrowid)

    def finish(self, record_id: int, outcome: str, exit_code: int | None = None, files_changed=(),
               produced: bool = False, entry_id: int | None = None, plan_done: int | None = None) -> None:
        """把占着的那一行改成真的结果。调用方开了事务就并进去（和记历史、commit 一起提交）。"""
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE tool_calls SET outcome=?, exit_code=?, files_changed=?, produced=?, entry_id=?, "
                "plan_done=?, ended_at=? WHERE id=?",
                (outcome, exit_code, json.dumps(list(files_changed), ensure_ascii=False), int(produced),
                 entry_id, plan_done, now_iso(), record_id))

    def discard(self, record_id: int) -> None:
        """被停、被取消、出错：删掉占着的那一行，指向它的 bg_jobs.tool_call_id 置空。自己一个小事务。"""
        with transaction(self.conn):
            drop_bg_job_refs(self.conn, "id = ?", (record_id,))
            self.conn.execute("DELETE FROM tool_calls WHERE id=?", (record_id,))

    def set_entry(self, record_id: int, entry_id: int) -> None:
        with transaction(self.conn):
            self.conn.execute("UPDATE tool_calls SET entry_id=? WHERE id=?", (entry_id, record_id))

    def get(self, record_id: int) -> CallRecord | None:
        r = self.conn.execute(f"SELECT {_COLS} FROM tool_calls WHERE id=?", (record_id,)).fetchone()
        return _row(r) if r else None

    def recent(self, task_id: str, n: int) -> list[CallRecord]:
        rows = self.conn.execute(
            f"SELECT {_COLS} FROM tool_calls WHERE task_id=? AND outcome <> 'running' "
            "ORDER BY id DESC LIMIT ?", (task_id, n)).fetchall()
        return [_row(r) for r in rows]

    def count(self, task_id: str) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM tool_calls WHERE task_id=? AND outcome NOT IN ('not_open', 'refused', 'running')",
            (task_id,)).fetchone()[0]

    def progress_since(self, task_id: str, after: int, limit: int) -> list[CallRecord]:
        rows = self.conn.execute(
            f"SELECT {_COLS} FROM tool_calls WHERE task_id=? AND id>? "
            "AND outcome NOT IN ('not_open','refused','running') ORDER BY id DESC LIMIT ?",
            (task_id, after, limit)).fetchall()
        return [_row(row) for row in rows]

    def changed_files(self, task_id: str) -> list[str]:
        """这个任务的工具记录里改过的工作目录文件（相对路径），去重，按第一次出现的顺序。"""
        seen: dict[str, None] = {}
        for (raw,) in self.conn.execute(
                "SELECT files_changed FROM tool_calls WHERE task_id=? AND outcome <> 'running' ORDER BY id",
                (task_id,)):
            for path in json.loads(raw):
                seen.setdefault(path, None)
        return list(seen)

    def called(self, task_id: str, tools: Collection[str]) -> bool:
        tools = list(tools)
        if not tools:
            return False
        q = ",".join("?" * len(tools))
        return self.conn.execute(
            f"SELECT 1 FROM tool_calls WHERE task_id=? AND tool IN ({q}) AND outcome <> 'running' LIMIT 1",
            (task_id, *tools)).fetchone() is not None


class StepGate:
    """每一步（工具调用、模型调用）开始前的检查：暂停或等回答中的任务不再开新的一步。"""

    def __init__(self, tasks: TaskStore) -> None:
        self._tasks = tasks
        self._checks: list[Callable[[Lease], Awaitable[None]]] = []

    def add_check(self, fn: Callable[[Lease], Awaitable[None]]) -> None:
        self._checks.append(fn)

    def _validate_runnable(self, lease: Lease) -> None:
        self._tasks.validate(lease)
        if self._tasks.get(lease.task_id).state in (TaskState.PAUSED, TaskState.WAITING_ANSWER):
            raise Parked("paused")

    async def check(self, lease: Lease) -> None:
        self._validate_runnable(lease)
        for fn in list(self._checks):
            await fn(lease)
            self._validate_runnable(lease)
