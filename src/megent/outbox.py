"""发件箱：先存后发、按任务按渠道排序、退避重试、作废留记录（第 3.6 节）。

客户端不进发件箱：它打开就读 outgoing，连着时控制服务推送（chat.appended）。
发往飞书等渠道的，每个渠道一行 outbox，由 OutboxSender 按下面的规则发。
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from datetime import date
from email.utils import parsedate_to_datetime
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from megent.chat_items import outgoing_item
from megent.db import now_iso, transaction
from megent.i18n import fmt_date, t
from megent.logs import log_event
from megent.secrets.redact import Redactor

if TYPE_CHECKING:
    from megent.channels.base import Channel

log = logging.getLogger("megent.outbox")

DEDUPE_SAFE_S = 3000              # 飞书按 uuid 去重管 1 小时，留 10 分钟余量
BACKOFF = (5, 10, 20, 40, 80, 160, 300)
PROBLEM_AFTER = 3
PUSH_TIMEOUT_S = 2.0


class OutgoingKind(StrEnum):
    TEXT = "text"
    CARD = "card"
    CARD_UPDATE = "card_update"
    FILE = "file"


def render_text(body: dict) -> str:
    """程序自己的话（text_key）按当前界面语言翻译；模型写的（text）原样。
    {"parts": [body, …]}：各部分分别渲染，用换行连起来。"""
    if "parts" in body:
        return "\n".join(render_text(p) for p in body["parts"])
    if "text_key" in body:
        params = body.get("params") or {}
        if body["text_key"] == "exam.blind_prompt" and isinstance(body.get("source_date"), str):
            try:
                source = body["source_date"]
                try:
                    when = date.fromisoformat(source[:10])
                except ValueError:
                    when = parsedate_to_datetime(source).date()
            except ValueError:
                pass
            else:
                params = {**params, "context": t("exam.blind_date", context=params["context"], date=fmt_date(when))}
        return t(body["text_key"], **params)
    return body["text"]


def backoff(n_failures: int) -> float:
    """第 n 次失败后等多久。"""
    return BACKOFF[min(max(n_failures, 1) - 1, len(BACKOFF) - 1)]


@dataclass(frozen=True)
class OutboxItem:
    id: int
    outgoing_id: int
    task_id: str | None
    channel: str
    kind: OutgoingKind
    body: dict
    attempts: int
    consecutive_failures: int
    next_attempt_at: float
    first_attempt_at: float | None
    sent_payload: dict | None = None
    attempt_uuid: str | None = None
    uuid_issued_at: float | None = None
    hold_until: float | None = None
    schedule_id: str | None = None


@dataclass(frozen=True)
class DeliveryResult:
    ok: bool
    external_id: str | None = None
    permanent: bool = False       # 对象已经不存在：作废
    error: str | None = None
    channel_down: bool = False    # 整个渠道不通：按渠道退避
    # 两个都为假：这条消息自己的问题


def needs_reconcile(item: OutboxItem, now: float) -> bool:
    """这个编号第一次用来发已经超过 DEDUPE_SAFE_S：对方可能不再按编号去重，重发前必须先核对。"""
    return item.uuid_issued_at is not None and now - item.uuid_issued_at > DEDUPE_SAFE_S


class Notifier:
    def __init__(self, conn: sqlite3.Connection, enabled_channels: Callable[[], list[str]],
                 push: Callable[[str, dict], Awaitable[None]], clock: Callable[[], float] = time.time,
                 redactor: Redactor | None = None, push_timeout_s: float = PUSH_TIMEOUT_S):
        self.conn = conn
        self.enabled_channels = enabled_channels
        self.push = push
        self.clock = clock
        self.redactor = redactor if redactor is not None else Redactor()
        self.push_timeout_s = push_timeout_s
        self.wakeup = asyncio.Event()
        self.card_view: Callable[[str], dict | None] = lambda card_id: None
        self.hold_for: Callable[..., float | None] | None = None
        self._push_lock = asyncio.Lock()

    def enqueue(self, task_id: str | None, kind: OutgoingKind, body: dict,
                channels: list[str] | None = None, purpose: str | None = None, *,
                schedule_id: str | None = None, hold: bool = True) -> int:
        """同步，只写库。调用方已开事务就并进去（一起提交或一起作废）。块里不能有 await。
        purpose：progress / plan / delivery / question / notice，写进 outgoing.purpose。"""
        body = self.redactor.redact_obj(body)
        targets = self.enabled_channels() if channels is None else channels
        created = now_iso()
        with transaction(self.conn):
            due = self.clock()
            hold_until = None
            if hold and self.hold_for is not None:
                hold_until = self.hold_for(task_id, purpose, due, schedule_id=schedule_id)
            cur = self.conn.execute(
                "INSERT INTO outgoing (task_id, kind, body, created_at, purpose, schedule_id, push_after)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (task_id, str(OutgoingKind(kind)), json.dumps(body, ensure_ascii=False), created, purpose,
                 schedule_id, hold_until))
            oid = cur.lastrowid
            if hold_until is None and self._earlier_deferred(oid, task_id, schedule_id):
                self.conn.execute("UPDATE outgoing SET push_after=? WHERE id=?", (due, oid))
            for ch in targets:
                self.conn.execute(
                    "INSERT INTO outbox (outgoing_id, task_id, channel, status, next_attempt_at, created_at, hold_until)"
                    " VALUES (?, ?, ?, 'pending', ?, ?, ?)", (oid, task_id, ch, due, created, hold_until))
        return oid

    async def announce(self, outgoing_id: int) -> None:
        """事务提交之后调。先叫醒发件箱，未扣留或已经到点时推给客户端。"""
        self.wakeup.set()
        await self._announce(outgoing_id)

    async def push_due(self) -> int:
        """推送到点的客户端消息。先清掉扣留时间，重启或推送失败时也只尝试一次。"""
        now = self.clock()
        rows = self.conn.execute(
            "SELECT id FROM outgoing WHERE push_after <= ? ORDER BY id", (now,)).fetchall()
        if rows:
            self.wakeup.set()
        pushed = 0
        for (outgoing_id,) in rows:
            pushed += await self._announce(outgoing_id, due_only=True)
        return pushed

    def _earlier_deferred(self, outgoing_id: int, task_id: str | None, schedule_id: str | None) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM outgoing WHERE id<? AND push_after IS NOT NULL"
            " AND task_id IS ? AND (task_id IS NOT NULL OR schedule_id IS ?) LIMIT 1",
            (outgoing_id, task_id, schedule_id),
        ).fetchone() is not None

    async def _announce(self, outgoing_id: int, *, due_only: bool = False) -> bool:
        async with self._push_lock:
            return await self._push_one(outgoing_id, due_only)

    async def _push_one(self, outgoing_id: int, due_only: bool) -> bool:
        try:
            with transaction(self.conn):
                row = self.conn.execute(
                    "SELECT id, task_id, kind, body, created_at, push_after, schedule_id, push_resolved"
                    " FROM outgoing WHERE id=?",
                    (outgoing_id,)).fetchone()
                if row is None or row[7] or (due_only and row[5] is None):
                    return False
                if row[5] is not None:
                    if row[5] > self.clock() or self._earlier_deferred(outgoing_id, row[1], row[6]):
                        return False
                    self.conn.execute(
                        "UPDATE outgoing SET push_after=NULL, push_resolved=1 WHERE id=?", (outgoing_id,),
                    )
            item = outgoing_item({"id": row[0], "task_id": row[1], "kind": row[2],
                                  "body": json.loads(row[3]), "created_at": row[4]}, self.card_view)
            if item is None:
                return False
            from megent.control.conversations import with_conversation
            item = with_conversation(self.conn, item)
            await asyncio.wait_for(self.push("chat.appended", {"item": item}), self.push_timeout_s)
            return True
        except Exception as e:   # CancelledError 不是 Exception，照常往外抛
            log_event(log, "notify.push_failed", outgoing_id=outgoing_id, error_type=type(e).__name__)
            return False

    async def say(self, task_id: str | None, kind: OutgoingKind, body: dict,
                  channels: list[str] | None = None) -> int:
        oid = self.enqueue(task_id, kind, body, channels)
        await self.announce(oid)
        return oid


_ITEM_SQL = ("SELECT o.id, o.outgoing_id, o.task_id, o.channel, g.kind, g.body, o.attempts,"
             " o.consecutive_failures, o.next_attempt_at, o.first_attempt_at, o.sent_payload,"
             " o.attempt_uuid, o.uuid_issued_at, o.hold_until, g.schedule_id"
             " FROM outbox o JOIN outgoing g ON g.id = o.outgoing_id")


def _item(r) -> OutboxItem:
    return OutboxItem(id=r[0], outgoing_id=r[1], task_id=r[2], channel=r[3], kind=OutgoingKind(r[4]),
                      body=json.loads(r[5]), attempts=r[6], consecutive_failures=r[7],
                      next_attempt_at=r[8], first_attempt_at=r[9],
                      sent_payload=json.loads(r[10]) if r[10] is not None else None,
                      attempt_uuid=r[11], uuid_issued_at=r[12], hold_until=r[13], schedule_id=r[14])


class OutboxStore:
    def __init__(self, conn: sqlite3.Connection, clock: Callable[[], float] = time.time):
        self.conn = conn
        self.clock = clock

    def _get(self, id: int) -> OutboxItem:
        return _item(self.conn.execute(_ITEM_SQL + " WHERE o.id = ?", (id,)).fetchone())

    def pending_item(self, id: int) -> OutboxItem | None:
        row = self.conn.execute(_ITEM_SQL + " WHERE o.id=? AND o.status='pending'", (id,)).fetchone()
        return _item(row) if row is not None else None

    def pending_groups(self, channel: str) -> list[list[OutboxItem]]:
        """按任务或提醒分组。每组按 id 取到第一条扣留的消息为止。"""
        rows = self.conn.execute(_ITEM_SQL + " WHERE o.channel = ? AND o.status = 'pending' ORDER BY o.id",
                                 (channel,)).fetchall()
        now = self.clock()
        groups: dict[tuple[str, str | None], list[OutboxItem]] = {}
        held: set[tuple[str, str | None]] = set()
        for r in rows:
            item = _item(r)
            key = ("task", item.task_id) if item.task_id is not None else ("schedule", item.schedule_id)
            if item.hold_until is not None and item.hold_until > now:
                held.add(key)
            if key not in held:
                groups.setdefault(key, []).append(item)
        return list(groups.values())

    def mark_attempt_started(self, id: int) -> OutboxItem:
        """每次真正往外发之前调：先记下"开始发了"和这次用的编号。"""
        now = self.clock()
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE outbox SET first_attempt_at = COALESCE(first_attempt_at, ?),"
                " attempt_uuid = COALESCE(attempt_uuid, CAST(id AS TEXT)),"
                " uuid_issued_at = COALESCE(uuid_issued_at, ?) WHERE id = ?", (now, now, id))
            return self._get(id)

    def rotate_uuid(self, id: int) -> None:
        """核对确认没发出去之后才调：编号换成下一个，uuid_issued_at 置空；first_attempt_at 不动。"""
        with transaction(self.conn):
            cur = self.conn.execute("SELECT attempt_uuid FROM outbox WHERE id = ?", (id,)).fetchone()[0]
            if cur is None:
                return
            base, sep, k = cur.rpartition("-")
            nxt = f"{base}-{int(k) + 1}" if sep else f"{cur}-1"
            self.conn.execute("UPDATE outbox SET attempt_uuid = ?, uuid_issued_at = NULL WHERE id = ?", (nxt, id))

    def save_payload(self, id: int, payload: dict) -> dict:
        """第一次往外发之前定下实际发送内容；已经有了就不改，返回库里那一份。"""
        with transaction(self.conn):
            self.conn.execute("UPDATE outbox SET sent_payload = ? WHERE id = ? AND sent_payload IS NULL",
                              (json.dumps(payload, ensure_ascii=False), id))
            return json.loads(self.conn.execute("SELECT sent_payload FROM outbox WHERE id = ?", (id,)).fetchone()[0])

    def is_claimed(self, channel: str, external_id: str) -> bool:
        return self.conn.execute("SELECT 1 FROM outbox WHERE channel = ? AND external_id = ? LIMIT 1",
                                 (channel, external_id)).fetchone() is not None

    def mark_sent(self, id: int, external_id: str | None, also: Callable[[], None] | None = None) -> None:
        """标成已发，并在同一个事务里调 also()（例如登记卡片在飞书的消息编号）。"""
        with transaction(self.conn):
            changed = self.conn.execute(
                "UPDATE outbox SET status='sent', external_id=?, sent_at=? WHERE id=? AND status='pending'",
                (external_id, now_iso(), id)).rowcount
            if changed and also is not None:
                also()

    def void(self, id: int, reason: str) -> None:
        self.conn.execute("UPDATE outbox SET status = 'void', void_reason = ? WHERE id = ? AND status = 'pending'",
                          (reason, id))

    def void_channel(self, channel: str, reason: str) -> int:
        cur = self.conn.execute(
            "UPDATE outbox SET status = 'void', void_reason = ? WHERE channel = ? AND status = 'pending'",
            (reason, channel))
        return cur.rowcount

    def mark_failed(self, id: int, error: str | None) -> int:
        """这条消息自己失败：它的连续失败次数加一，按它自己的次数退避。返回新的连续失败次数。"""
        with transaction(self.conn):
            n = self.conn.execute("SELECT consecutive_failures FROM outbox WHERE id = ?", (id,)).fetchone()[0] + 1
            self.conn.execute(
                "UPDATE outbox SET consecutive_failures = ?, attempts = attempts + 1, next_attempt_at = ?,"
                " last_error = ? WHERE id = ?", (n, self.clock() + backoff(n), error, id))
        return n

    def mark_channel_down(self, channel: str, item_id: int, error: str | None) -> int:
        """整个渠道不通：按渠道退避；那条消息只加 attempts、记 last_error。返回渠道的连续失败次数。"""
        with transaction(self.conn):
            row = self.conn.execute("SELECT consecutive_failures FROM channel_health WHERE channel = ?",
                                    (channel,)).fetchone()
            n = (row[0] if row else 0) + 1
            nxt = self.clock() + backoff(n)
            if row is None:
                self.conn.execute(
                    "INSERT INTO channel_health (channel, consecutive_failures, next_attempt_at, last_error, since)"
                    " VALUES (?, ?, ?, ?, ?)", (channel, n, nxt, error, now_iso()))
            else:
                self.conn.execute(
                    "UPDATE channel_health SET consecutive_failures = ?, next_attempt_at = ?, last_error = ?,"
                    " since = COALESCE(since, ?) WHERE channel = ?", (n, nxt, error, now_iso(), channel))
            self.conn.execute("UPDATE outbox SET attempts = attempts + 1, last_error = ? WHERE id = ?",
                              (error, item_id))
        return n

    def mark_channel_ok(self, channel: str) -> None:
        self.conn.execute(
            "UPDATE channel_health SET consecutive_failures = 0, next_attempt_at = 0, last_error = NULL,"
            " since = NULL WHERE channel = ?", (channel,))

    def channel_ready(self, channel: str) -> bool:
        row = self.conn.execute("SELECT next_attempt_at FROM channel_health WHERE channel = ?",
                                (channel,)).fetchone()
        return row is None or row[0] <= self.clock()

    def channel_problem(self, channel: str) -> dict | None:
        """按还没解决的故障算：渠道连续不通 ≥ 3 次，或者还有 pending 且自己连续失败 ≥ 3 次的消息。"""
        reason = None
        row = self.conn.execute("SELECT consecutive_failures, last_error FROM channel_health WHERE channel = ?",
                                (channel,)).fetchone()
        if row and row[0] >= PROBLEM_AFTER:
            reason = row[1]
        else:
            item = self.conn.execute(
                "SELECT last_error FROM outbox WHERE channel = ? AND status = 'pending'"
                " AND consecutive_failures >= ? ORDER BY id LIMIT 1", (channel, PROBLEM_AFTER)).fetchone()
            if item is None:
                return None
            reason = item[0]
        return {"text_key": "health.outbox_failing", "params": {"channel": channel, "reason": reason}}


class OutboxSender:
    def __init__(self, channel: Channel, store: OutboxStore, is_still_valid: Callable[[OutboxItem], bool],
                 on_sent: Callable[[OutboxItem, str | None], None] = lambda i, e: None,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep):
        self.channel = channel
        self.store = store
        self.is_still_valid = is_still_valid
        self.on_sent = on_sent
        self.clock = clock
        self.sleep = sleep

    def _record_sent(self, item: OutboxItem, external_id: str | None) -> None:
        self.store.mark_sent(item.id, external_id, also=lambda: self.on_sent(item, external_id))
        self.store.mark_channel_ok(self.channel.name)

    async def run_once(self) -> int:
        """发一轮，返回这次发出去的条数。规则见 Task 19 / 第 3.6 节。"""
        ch, store = self.channel, self.store
        now = self.clock()
        if not store.channel_ready(ch.name):          # 整个渠道还在退避：这一轮谁都不试
            return 0
        sent = 0
        for group in store.pending_groups(ch.name):
            for queued in group:
                item = store.pending_item(queued.id)
                if item is None:
                    continue
                if item.next_attempt_at > now:        # 这条自己还在等重试间隔：不提前试它
                    if item.consecutive_failures >= PROBLEM_AFTER:
                        continue                      # 它连续失败 3 次了，同组后面的不再等它
                    break                             # 否则同组后面的跟着等
                if not self.is_still_valid(item):     # 卡已经答过或作废了
                    if item.first_attempt_at is None:  # 从没往外发过：直接作废
                        store.void(item.id, "card_no_longer_open"); continue
                    found = await ch.reconcile(item)  # 发过、结果不明：先查
                    if found is None:
                        store.void(item.id, "card_no_longer_open"); continue
                    if found.ok:
                        self._record_sent(item, found.external_id); continue
                    store.mark_channel_down(ch.name, item.id, found.error)   # 查不了：等渠道好了再查
                    return sent
                result = None
                if needs_reconcile(item, self.clock()):   # 用轮到这一条时的时间判断
                    result = await ch.reconcile(item)
                    if store.pending_item(item.id) is None:
                        continue
                    if result is None:
                        store.rotate_uuid(item.id)        # 确认没发出去：这时才换编号
                if result is None:
                    item = store.mark_attempt_started(item.id)   # 先记下再发
                    result = await ch.deliver(item)
                if result.ok:
                    self._record_sent(item, result.external_id); sent += 1
                elif result.permanent:
                    store.void(item.id, "target_gone"); store.mark_channel_ok(ch.name)
                elif result.channel_down:
                    store.mark_channel_down(ch.name, item.id, result.error)
                    return sent                       # 渠道不通，换别的消息也一样
                else:
                    store.mark_channel_ok(ch.name)    # 渠道是通的，是这条自己的问题
                    if store.mark_failed(item.id, result.error) < PROBLEM_AFTER:
                        break                         # 不到 3 次：同组后面的等着
        return sent

    async def run_forever(self, wakeup: asyncio.Event, poll_s: float = 1.0) -> None:
        """后台发送循环：run_once 出错不退出，按退避等一下接着跑。"""
        errors = 0
        while True:
            try:
                await self.run_once()
                errors = 0
            except Exception as e:   # CancelledError 照常往外抛
                errors += 1
                log_event(log, "outbox.loop_error", channel=self.channel.name, error_type=type(e).__name__)
                await self.sleep(backoff(errors))
                continue
            try:
                await asyncio.wait_for(wakeup.wait(), poll_s)
            except TimeoutError:
                pass
            wakeup.clear()
