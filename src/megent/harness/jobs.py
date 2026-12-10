"""长命令转后台（设计第 7.5 节、Stage 2.5 §5.6）：通过本机进程登记表追踪与停止后台作业。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from agentscope.message import TextBlock, ToolResultState
from agentscope.tool import ToolChunk

from megent.db import now_iso, transaction
from megent.harness import limits
from megent.hostrun.procs import ProcRegistry
from megent.logs import log_event
from megent.paths import Paths

if TYPE_CHECKING:
    from megent.tools.service_tools import ServiceTools, ToolOutcome

log = logging.getLogger("megent.harness.jobs")

JOB_KEY: ContextVar[str | None] = ContextVar("megent_job_key", default=None)

TAIL_CHARS = 2000
DEFAULT_WAIT_S = 60.0

_SAFE_CALL_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def job_key_for(call_id: str) -> str:
    """将模型传来的 call_id 转成安全的作业标记段（不含分隔符或路径穿越字符）。"""
    return call_id if _SAFE_CALL_ID.match(call_id) else "h" + hashlib.sha256(call_id.encode()).hexdigest()[:32]


def _exit_code(chunk: ToolChunk) -> int:
    code = (chunk.metadata or {}).get("exit_code")
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    return 1 if ToolResultState(chunk.state) == ToolResultState.ERROR else 0


def _output(chunk: ToolChunk) -> bytes:
    """文字块拼起来，只留最后 JOB_OUTPUT_MAX_BYTES 字节（JobStatus 给的是末尾）。"""
    raw = "".join(b.text for b in chunk.content if isinstance(b, TextBlock)).encode()
    cap = limits.JOB_OUTPUT_MAX_BYTES
    return raw if len(raw) <= cap else raw[len(raw) - cap :]


def _since(iso: str) -> float:
    try:
        start = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return max(0.0, (datetime.now(timezone.utc) - start).total_seconds())


class Jobs:
    """Tracks long-running Bash commands and stops or inspects them via ProcRegistry."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        paths: Paths,
        sandbox_for: Callable[[str], object | None],
        registry: ProcRegistry,
    ) -> None:
        self.conn = conn
        self._paths = paths
        self._sandbox_for = sandbox_for
        self._registry = registry
        self._running: dict[tuple[str, str], asyncio.Task] = {}
        self._job_keys: dict[tuple[str, str], str] = {}
        self._started: dict[tuple[str, str], float] = {}
        self._stopping: set[tuple[str, str]] = set()
        self._confirming: dict[tuple[str, str], asyncio.Task | None] = {}

    # ---- 工具网关用 ----

    async def run_bash(
        self,
        task_id: str,
        generation: int,
        record_id: int | None,
        call_id: str,
        coro_factory: Callable[[], Awaitable[ToolChunk]],
    ) -> tuple[ToolChunk | None, str | None]:
        """跑完了返回 (chunk, None)；BACKGROUND_AFTER_S 秒还没完就登记成作业，返回 (None, 作业编号)。"""
        job_key = JOB_KEY.get() or job_key_for(call_id)
        started, started_at = time.monotonic(), now_iso()
        task = asyncio.create_task(coro_factory())
        try:
            await asyncio.wait({task}, timeout=limits.BACKGROUND_AFTER_S)
        except BaseException:
            task.cancel()
            raise
        if task.done():
            return task.result(), None
        try:
            job_id = self._register(task_id, generation, record_id, started_at)
        except BaseException:
            task.cancel()
            raise
        key = (task_id, job_id)
        self._running[key] = task
        self._job_keys[key] = job_key
        self._started[key] = started
        task.add_done_callback(lambda t, key=key: self._on_done(key, t))
        log_event(log, "job.started", task_id=task_id, job_id=job_id)
        return None, job_id

    def _register(self, task_id: str, generation: int, record_id: int | None, started_at: str) -> str:
        with transaction(self.conn):
            ids = [r[0] for r in self.conn.execute("SELECT id FROM bg_jobs WHERE task_id=?", (task_id,))]
            n = max((int(i[1:]) for i in ids if i[1:].isdigit()), default=0) + 1
            job_id = f"j{n}"
            out = self._paths.task_dirs(task_id).jobs / f"{job_id}.out"
            self.conn.execute(
                "INSERT INTO bg_jobs(id, task_id, generation, tool_call_id, status, output_path, started_at) "
                "VALUES (?,?,?,?,'running',?,?)",
                (job_id, task_id, generation, record_id, str(out), started_at),
            )
        return job_id

    def _forget(self, key: tuple[str, str]) -> asyncio.Task | None:
        self._job_keys.pop(key, None)
        self._started.pop(key, None)
        self._confirming.pop(key, None)
        return self._running.pop(key, None)

    def _cancel_confirm(self, key: tuple[str, str]) -> None:
        confirm = self._confirming.get(key)
        if confirm is not None:
            confirm.cancel()
            self._confirming[key] = None

    def _unconfirmed(self, key: tuple[str, str]) -> bool:
        if key not in self._confirming:
            return False
        confirm = self._confirming[key]
        return confirm is None or confirm.done()

    def _on_done(self, key: tuple[str, str], task: asyncio.Task) -> None:
        if key in self._stopping or key in self._confirming:
            return
        if task.cancelled():
            if self._running.get(key) is task:
                self._forget(key)
                self._end(key, "lost", None)
            return
        task.exception()
        if self._running.get(key) is not task:
            return
        if self._sandbox_for(key[0]) is None:
            self._forget(key)
            self._record_done(key, task)
            return
        self._confirming[key] = asyncio.create_task(self._settle(key, task))

    async def _settle(self, key: tuple[str, str], task: asyncio.Task) -> None:
        task_id, job_id = key
        try:
            job_key = self._job_keys[key]
            if self._sandbox_for(task_id) is None:
                gone = True
            else:
                alive = len(self._registry.find(task_id=task_id, job=job_key))
                if alive == 0:
                    gone = True
                else:
                    log_event(log, "job.group_still_alive", task_id=task_id, job_id=job_id, alive=alive)
                    gone = await self._group_gone(task_id, job_key)
        except Exception as e:
            log_event(log, "job.exec_failed", task_id=task_id, error_type=type(e).__name__)
            gone = False
        if self._running.get(key) is not task or key in self._stopping:
            return
        if not gone:
            self._confirming[key] = None
            log_event(log, "job.end_unconfirmed", task_id=task_id, job_id=job_id)
            return
        self._forget(key)
        self._record_done(key, task)

    async def _recheck(self, key: tuple[str, str]) -> None:
        task = self._running.get(key)
        if task is None or key in self._stopping or not self._unconfirmed(key):
            return
        job_key = self._job_keys[key]
        if self._sandbox_for(key[0]) is None:
            gone = True
        else:
            gone = len(self._registry.find(task_id=key[0], job=job_key)) == 0
        if self._running.get(key) is not task or key in self._stopping or not self._unconfirmed(key):
            return
        if gone:
            self._forget(key)
            self._record_done(key, task)

    def _record_done(self, key: tuple[str, str], task: asyncio.Task) -> None:
        task_id, job_id = key
        exc = task.exception()
        if exc is not None:
            data, code = f"{type(exc).__name__}: {exc}".encode()[-limits.JOB_OUTPUT_MAX_BYTES :], 1
        else:
            chunk = task.result()
            data, code = _output(chunk), _exit_code(chunk)
        try:
            (self._paths.task_dirs(task_id).jobs / f"{job_id}.out").write_bytes(data)
        except OSError as e:
            log_event(log, "job.output_write_failed", task_id=task_id, job_id=job_id, error_type=type(e).__name__)
        try:
            self._end(key, "done", code)
        except Exception as e:
            log_event(log, "job.record_failed", task_id=task_id, job_id=job_id, error_type=type(e).__name__)
            return
        extra = {"error_type": type(exc).__name__} if exc is not None else {}
        log_event(log, "job.done", task_id=task_id, job_id=job_id, exit_code=code, **extra)

    def _end(self, key: tuple[str, str], status: str, exit_code: int | None) -> None:
        task_id, job_id = key
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE bg_jobs SET status=?, exit_code=?, ended_at=? WHERE task_id=? AND id=? AND status='running'",
                (status, exit_code, now_iso(), task_id, job_id),
            )

    # ---- 运行结束时 ----

    def stop_all_for(self, task_id: str) -> int:
        """任务这次运行结束时调（停沙箱之前）：还在跑的作业取消等待、记 lost，返回个数。"""
        keys = [k for k in self._running if k[0] == task_id]
        for key in keys:
            self._cancel_confirm(key)
            task = self._forget(key)
            if task is not None:
                task.cancel()
        with transaction(self.conn):
            n = self.conn.execute(
                "UPDATE bg_jobs SET status='lost', ended_at=? WHERE task_id=? AND status='running'",
                (now_iso(), task_id),
            ).rowcount
        if n:
            log_event(log, "job.lost", task_id=task_id, count=n)
        return n

    # ---- 查看、等待、停止 ----

    def _status(self, task_id: str, job_id: str) -> tuple[str | None, int | None]:
        row = self.conn.execute(
            "SELECT status, exit_code FROM bg_jobs WHERE task_id=? AND id=?",
            (task_id, job_id),
        ).fetchone()
        if row is None:
            return None, None
        if row[0] == "running" and (task_id, job_id) not in self._running:
            self._end((task_id, job_id), "lost", None)
            return "lost", None
        return row[0], row[1]

    def _elapsed(self, key: tuple[str, str]) -> int:
        if key in self._started:
            return int(time.monotonic() - self._started[key])
        row = self.conn.execute("SELECT started_at FROM bg_jobs WHERE task_id=? AND id=?", key).fetchone()
        return int(_since(row[0])) if row else 0

    def _tail(self, task_id: str, job_id: str) -> str:
        try:
            data = (self._paths.task_dirs(task_id).jobs / f"{job_id}.out").read_bytes()
        except OSError:
            return ""
        return data.decode(errors="replace")[-TAIL_CHARS:]

    def describe(self, task_id: str, job_id: str) -> tuple[str, str]:
        """(给 agent 的文字, outcome)。outcome：还在跑 pending；结束了退出码 0 ok；其余 error。"""
        status, code = self._status(task_id, job_id)
        if status is None:
            return f"没有后台作业 {job_id}。", "error"
        if status == "running":
            return f"{job_id}：还在跑（已跑 {self._elapsed((task_id, job_id))} 秒）", "pending"
        if status == "done":
            return (
                f"{job_id}：结束了，退出码 {code}。最后的输出：\n{self._tail(task_id, job_id)}",
                "ok" if code == 0 else "error",
            )
        if status == "stopped":
            return f"{job_id} 已停掉。", "error"
        return f"{job_id}：任务上一次运行结束时它还没跑完，已经停了，没有结果。", "error"

    def exit_code(self, task_id: str, job_id: str) -> int | None:
        return self._status(task_id, job_id)[1]

    async def wait(self, task_id: str, job_id: str, timeout: float) -> tuple[str, str]:
        """最多等 timeout 秒（上限 JOB_WAIT_MAX_S）；到时间还没跑完就是 pending。"""
        key = (task_id, job_id)
        task = self._running.get(key)
        if task is not None:
            limit = max(0.0, min(float(timeout), limits.JOB_WAIT_MAX_S))
            deadline = time.monotonic() + limit
            await asyncio.wait({task}, timeout=limit)
            if task.done():
                self._on_done(key, task)
            while key in self._running and key in self._confirming:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                confirm = self._confirming.get(key)
                if confirm is not None and not confirm.done():
                    await asyncio.wait({confirm}, timeout=remaining)
                    continue
                await self._recheck(key)
                if key in self._running:
                    await asyncio.sleep(max(0.0, min(limits.JOB_STOP_POLL_S, deadline - time.monotonic())))
        return self.describe(task_id, job_id)

    async def stop(self, task_id: str, job_id: str) -> tuple[str, str]:
        """确认进程组真的没了才记 stopped；没能确认就照旧 running。"""
        key = (task_id, job_id)
        if key not in self._running:
            return self.describe(task_id, job_id)
        job_key = self._job_keys[key]
        self._cancel_confirm(key)
        gone = False
        self._stopping.add(key)
        try:
            gone = await self._group_gone(task_id, job_key)
        finally:
            self._stopping.discard(key)
            task = self._running.get(key)
            if not gone and task is not None and task.done() and key not in self._confirming:
                self._confirming[key] = None
        if not gone:
            log_event(log, "job.stop_unconfirmed", task_id=task_id, job_id=job_id)
            return (
                f"{job_id} 没能停下来：进程还在，可能还在改工作目录里的文件。先别依赖它在写的那些文件。",
                "error",
            )
        task = self._forget(key)
        if task is None:
            return self.describe(task_id, job_id)
        task.cancel()
        self._end(key, "stopped", None)
        log_event(log, "job.stopped", task_id=task_id, job_id=job_id)
        return f"{job_id} 已停掉。", "error"

    async def _group_gone(self, task_id: str, job_key: str) -> bool:
        if self._sandbox_for(task_id) is None:
            return True
        return await self._registry.stop(task_id=task_id, job=job_key)

    # ---- 三个工具的处理器 ----

    def register(self, service: "ServiceTools") -> None:
        service.register("JobStatus", self._tool_status)
        service.register("JobWait", self._tool_wait)
        service.register("JobStop", self._tool_stop)

    def _outcome(self, task_id: str, job_id: str, text: str, outcome: str) -> "ToolOutcome":
        from megent.tools.service_tools import ToolOutcome

        state = ToolResultState.ERROR if outcome == "error" else ToolResultState.SUCCESS
        code = self.exit_code(task_id, job_id) if outcome != "pending" else None
        return ToolOutcome(text, state, outcome=outcome, exit_code=code)

    async def _tool_status(self, lease, cfg, args, record_id) -> "ToolOutcome":
        await self._recheck((lease.task_id, args["job_id"]))
        text, outcome = self.describe(lease.task_id, args["job_id"])
        return self._outcome(lease.task_id, args["job_id"], text, outcome)

    async def _tool_wait(self, lease, cfg, args, record_id) -> "ToolOutcome":
        text, outcome = await self.wait(lease.task_id, args["job_id"], args.get("timeout_s", DEFAULT_WAIT_S))
        return self._outcome(lease.task_id, args["job_id"], text, outcome)

    async def _tool_stop(self, lease, cfg, args, record_id) -> "ToolOutcome":
        text, outcome = await self.stop(lease.task_id, args["job_id"])
        return self._outcome(lease.task_id, args["job_id"], text, outcome)
