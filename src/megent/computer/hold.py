"""屏幕占用、可撤销令牌、剪贴板清理、空闲释放与被拒计数（设计 §5.2、§5.5、§5.9）。"""
from __future__ import annotations

import asyncio
import logging
import secrets
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import wraps
from datetime import datetime, timezone
from typing import Any

from megent.computer.api import ComputerApi, HelperError, HelperInfo
from megent.db import transaction
from megent.harness.limits import (
    COMPUTER_DL_AMBIGUOUS_S,
    COMPUTER_IDLE_RELEASE_MIN,
    COMPUTER_REFUSALS_MAX,
    COMPUTER_TAKEOVER_MAX_H,
)
from megent.tasks.store import TERMINAL, TaskStore

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class HoldRow:
    state: str
    task_id: str | None
    drawer: str | None
    token: str | None
    since: str | None
    last_used_at: str | None
    takeover_at: str | None
    refusals: int


def _announces(method):
    """After the call, tell listeners (the client's menu bar icon) if who holds the computer changed."""
    @wraps(method)
    async def wrapper(self, *args, **kwargs):
        before = self._seen()
        try:
            return await method(self, *args, **kwargs)
        finally:
            await self._announce_if_changed(before)
    return wrapper


class ComputerHold:
    COMPUTER_KINDS = ("computer_act", "computer_upload")

    def __init__(
        self,
        conn: sqlite3.Connection,
        settings: Any,
        api: ComputerApi,
        tasks: TaskStore,
        clock: Callable[[], float] = time.time,
        check: Any = None,
    ) -> None:
        self._conn = conn
        self._settings = settings
        self._api = api
        self._tasks = tasks
        self._clock = clock
        self.check = check
        self.on_cleared: Callable[[str], None] | None = None
        self.on_resync: Callable[[], Awaitable[None]] | None = None
        self.on_check_failed: Callable[[list[Any]], Awaitable[None]] | None = None
        self.on_change: Callable[[], Awaitable[None]] | None = None
        self._lock = asyncio.Lock()
        self._instance: str | None = None
        self._refusals: dict[str, int] = {}

    def _seen(self) -> tuple[str, str | None]:
        try:
            r = self.row()
        except sqlite3.Error:
            return ("", None)
        return r.state, r.task_id

    async def _announce_if_changed(self, before: tuple[str, str | None]) -> None:
        if self.on_change is None or self._seen() == before:
            return
        try:
            await self.on_change()
        except Exception as e:  # a lost notification must never break the hold itself
            _log.warning("computer.hold_announce_failed %s", type(e).__name__)

    def _now_iso(self) -> str:
        return datetime.fromtimestamp(float(self._clock()), timezone.utc).isoformat()

    def row(self) -> HoldRow:
        r = self._conn.execute(
            "SELECT state, task_id, drawer, token, since, last_used_at, takeover_at, refusals "
            "FROM computer_hold WHERE id=1"
        ).fetchone()
        return HoldRow(
            state=r[0],
            task_id=r[1],
            drawer=r[2],
            token=r[3],
            since=r[4],
            last_used_at=r[5],
            takeover_at=r[6],
            refusals=int(r[7]),
        )

    def token(self, task_id: str) -> str | None:
        r = self.row()
        if r.state in ("held", "handing_back") and r.task_id == task_id:
            return r.token
        return None

    def touch(self, task_id: str) -> None:
        with transaction(self._conn):
            self._conn.execute(
                "UPDATE computer_hold SET last_used_at=? "
                "WHERE id=1 AND task_id=? AND state IN ('held', 'handing_back')",
                (self._now_iso(), task_id),
            )

    async def _safe_revoke(self) -> None:
        try:
            await self._api.revoke()
        except HelperError:
            pass

    async def _safe_clear_pasteboard(self) -> None:
        try:
            await self._api.clear_pasteboard()
        except HelperError:
            pass

    async def _safe_hold_awake(self, on: bool) -> None:
        try:
            await self._api.hold_awake(on)
        except HelperError:
            pass

    @_announces
    async def acquire(self, task_id: str, drawer: str) -> str:
        """申请电脑占用。回 '' 表示成功，否则回 i18n 键。"""
        if not self._settings.get("computer.enabled"):
            return "computer.disabled"

        # Establish the helper session before locking. Its connect callback resyncs this hold.
        try:
            info = await self._api.ping()
        except HelperError:
            return "computer.helper_down"
        problems = await self.check.quick() if self.check is not None else []

        async with self._lock:
            if not self._settings.get("computer.enabled"):
                return "computer.disabled"
            if problems:
                self._settings.set("computer.enabled", False)
                await self._release_locked(None)
                if self.on_check_failed is not None:
                    try:
                        await self.on_check_failed(problems)
                    except Exception:
                        _log.warning("on_check_failed callback failed", exc_info=True)
                return "computer.disabled"
            if self._instance != info.instance:
                await self._resync_locked(info)
            r = self.row()
            if r.state in ("takeover", "handing_back"):
                return "computer.in_takeover"
            if r.state == "held":
                if r.task_id != task_id:
                    return "computer.busy"
                now_s = self._now_iso()
                with transaction(self._conn):
                    cur = self._conn.execute(
                        "UPDATE computer_hold SET last_used_at=? "
                        "WHERE id=1 AND state='held' AND task_id=?",
                        (now_s, task_id),
                    )
                return "" if cur.rowcount == 1 else "computer.busy"

            tok = secrets.token_hex(16)
            try:
                await self._api.set_token(tok)
                await self._api.clear_pasteboard()
                await self._api.hold_awake(True)
            except HelperError:
                return "computer.helper_down"

            now_s = self._now_iso()
            now_ts = float(self._clock())
            with transaction(self._conn):
                cur = self._conn.execute(
                    "UPDATE computer_hold "
                    "SET task_id=?, drawer=?, token=?, state='held', since=?, last_used_at=?, "
                    "    takeover_at=NULL, refusals=0 "
                    "WHERE id=1 AND state='free'",
                    (task_id, drawer, tok, now_s, now_s),
                )
                if cur.rowcount != 1:
                    await self._safe_revoke()
                    return "computer.busy"
                self._conn.execute(
                    "INSERT INTO computer_hold_log (task_id, drawer, from_ts, to_ts) "
                    "VALUES (?, ?, ?, NULL)",
                    (task_id, drawer, now_ts),
                )
            self._refusals[task_id] = 0
            return ""

    async def _release_locked(self, task_id: str | None) -> bool:
        r = self.row()
        if r.state == "free":
            return False
        if task_id is not None and r.task_id != task_id:
            return False

        await self._safe_revoke()
        await self._safe_clear_pasteboard()
        await self._safe_hold_awake(False)

        now_ts = float(self._clock())
        with transaction(self._conn):
            if task_id is None:
                cur = self._conn.execute(
                    "UPDATE computer_hold "
                    "SET task_id=NULL, drawer=NULL, token=NULL, state='free', "
                    "    since=NULL, last_used_at=NULL, takeover_at=NULL, refusals=0 "
                    "WHERE id=1 AND state != 'free'"
                )
            else:
                cur = self._conn.execute(
                    "UPDATE computer_hold "
                    "SET task_id=NULL, drawer=NULL, token=NULL, state='free', "
                    "    since=NULL, last_used_at=NULL, takeover_at=NULL, refusals=0 "
                    "WHERE id=1 AND state != 'free' AND task_id=?",
                    (task_id,),
                )
            if cur.rowcount != 1:
                return False
            self._conn.execute(
                "UPDATE computer_hold_log SET to_ts=? WHERE to_ts IS NULL",
                (now_ts,),
            )
        if r.task_id:
            self._refusals.pop(r.task_id, None)
            if self.on_cleared is not None:
                self.on_cleared(r.task_id)
        return True

    @_announces
    async def release(self, task_id: str) -> bool:
        async with self._lock:
            return await self._release_locked(task_id)

    @_announces
    async def force_release(self) -> bool:
        """不管当前谁占着、接手还是交还中，一律收回并释放。"""
        async with self._lock:
            return await self._release_locked(None)

    @_announces
    async def enter_takeover(self, task_id: str) -> bool:
        async with self._lock:
            r = self.row()
            if r.state != "held" or r.task_id != task_id:
                return False
            await self._safe_revoke()
            now_s = self._now_iso()
            with transaction(self._conn):
                cur = self._conn.execute(
                    "UPDATE computer_hold SET state='takeover', token=NULL, takeover_at=? "
                    "WHERE id=1 AND state='held' AND task_id=?",
                    (now_s, task_id),
                )
                changed = cur.rowcount == 1
            if changed and self.on_cleared is not None:
                self.on_cleared(task_id)
            return changed

    @_announces
    async def begin_handback(self, task_id: str) -> str | None:
        async with self._lock:
            r = self.row()
            if r.state != "takeover" or r.task_id != task_id:
                return None
            tok = secrets.token_hex(16)
            try:
                await self._api.clear_pasteboard()
                await self._api.set_token(tok)
            except HelperError:
                return None
            now_s = self._now_iso()
            with transaction(self._conn):
                cur = self._conn.execute(
                    "UPDATE computer_hold SET state='handing_back', token=?, last_used_at=? "
                    "WHERE id=1 AND state='takeover' AND task_id=?",
                    (tok, now_s, task_id),
                )
                if cur.rowcount != 1:
                    await self._safe_revoke()
                    return None
            return tok

    @_announces
    async def finish_handback(self, task_id: str) -> bool:
        async with self._lock:
            now_s = self._now_iso()
            with transaction(self._conn):
                cur = self._conn.execute(
                    "UPDATE computer_hold SET state='held', last_used_at=? "
                    "WHERE id=1 AND state='handing_back' AND task_id=?",
                    (now_s, task_id),
                )
                return cur.rowcount == 1

    @_announces
    async def abort_handback(self, task_id: str) -> bool:
        async with self._lock:
            r = self.row()
            if r.state != "handing_back" or r.task_id != task_id:
                return False
            await self._safe_revoke()
            now_s = self._now_iso()
            with transaction(self._conn):
                cur = self._conn.execute(
                    "UPDATE computer_hold SET state='takeover', token=NULL, takeover_at=? "
                    "WHERE id=1 AND state='handing_back' AND task_id=?",
                    (now_s, task_id),
                )
                return cur.rowcount == 1

    def pending_card(self, task_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM approvals ap "
            "JOIN actions ac ON ac.id = ap.action_id "
            "WHERE ac.task_id=? AND ac.kind IN ('computer_act', 'computer_upload') "
            "AND (ap.status IN ('pending', 'approved') OR (ap.status='used' AND ac.status='sent')) LIMIT 1",
            (task_id,),
        ).fetchone()
        return row is not None

    @_announces
    async def reap(self) -> list[tuple[str, str]]:
        async with self._lock:
            r = self.row()
            now_ts = float(self._clock())
            if r.state == "held" and r.task_id and r.last_used_at:
                elapsed = now_ts - datetime.fromisoformat(r.last_used_at).timestamp()
                if elapsed >= COMPUTER_IDLE_RELEASE_MIN * 60 and not self.pending_card(r.task_id):
                    tid = r.task_id
                    if await self._release_locked(tid):
                        return [(tid, "idle_released")]
            elif r.state == "takeover" and r.task_id and r.takeover_at:
                elapsed = now_ts - datetime.fromisoformat(r.takeover_at).timestamp()
                if elapsed >= COMPUTER_TAKEOVER_MAX_H * 3600:
                    tid = r.task_id
                    if await self._release_locked(tid):
                        return [(tid, "takeover_expired")]
            return []

    def note_refusal(self, task_id: str, severe: bool) -> bool:
        n = self._refusals.get(task_id, 0) + 1
        self._refusals[task_id] = n
        with transaction(self._conn):
            self._conn.execute(
                "UPDATE computer_hold SET refusals=? WHERE id=1 AND task_id=?",
                (n, task_id),
            )
        return bool(severe or n >= COMPUTER_REFUSALS_MAX)

    def note_success(self, task_id: str) -> None:
        self._refusals[task_id] = 0
        with transaction(self._conn):
            self._conn.execute(
                "UPDATE computer_hold SET refusals = 0 WHERE id=1 AND task_id=?",
                (task_id,),
            )

    async def on_task_ended(self, task_id: str) -> None:
        await self.release(task_id)

    async def resync(self, info: HelperInfo) -> None:
        # The helper holds its connection gate during this callback. An operation
        # already inside the hold lock may itself be waiting for that gate.
        if self._lock.locked():
            self._instance = None
            return
        async with self._lock:
            await self._resync_locked(info)

    async def _resync_locked(self, info: HelperInfo) -> None:
        if self._instance == info.instance:
            return
        r = self.row()
        if self._settings.get("computer.enabled") and r.state in ("held", "handing_back") and r.token:
            try:
                await self._api.set_token(r.token)
                await self._api.clear_pasteboard()
                await self._api.hold_awake(True)
            except HelperError:
                return
        if self._settings.get("computer.enabled") and self.on_resync is not None:
            try:
                await self.on_resync()
            except HelperError:
                return
        self._instance = info.instance

    @_announces
    async def startup(self) -> None:
        async with self._lock:
            r = self.row()
            if r.state == "free":
                return
            task = self._tasks.get(r.task_id) if r.task_id else None
            if not self._settings.get("computer.enabled") or task is None or task.state in TERMINAL:
                await self._release_locked(None)
                return
            if r.state == "handing_back" and r.task_id:
                await self._safe_revoke()
                now_s = self._now_iso()
                with transaction(self._conn):
                    self._conn.execute(
                        "UPDATE computer_hold SET state='takeover', token=NULL, takeover_at=? "
                        "WHERE id=1 AND state='handing_back' AND task_id=?",
                        (now_s, r.task_id),
                    )
                return
            if r.state == "held" and r.token:
                try:
                    await self._api.set_token(r.token)
                except HelperError:
                    pass

    def holder_at(self, drawer: str, ts: float) -> tuple[str | None, bool]:
        """返回 (那一刻在这个抽屉占着的任务或 None, 是否落在刚换手后的归属不明窗口)。"""
        ambig = self._conn.execute(
            "SELECT 1 FROM computer_hold_log "
            "WHERE drawer=? AND to_ts IS NOT NULL AND to_ts >= ? AND to_ts <= ? LIMIT 1",
            (drawer, ts - COMPUTER_DL_AMBIGUOUS_S, ts),
        ).fetchone()
        holder = self._conn.execute(
            "SELECT task_id FROM computer_hold_log "
            "WHERE drawer=? AND from_ts <= ? AND (to_ts IS NULL OR to_ts >= ?) "
            "ORDER BY id DESC LIMIT 1",
            (drawer, ts, ts),
        ).fetchone()
        return (holder[0] if holder else None, ambig is not None)
