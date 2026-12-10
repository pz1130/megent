"""飞书断线补收（第 3.1 节"断线期间的消息补收"）。

"读到哪了"记的是补收已经按顺序处理到哪一条；实时推来的消息一律不推进它（Review Focus 2）。
补收期间实时消息先攒着，补收跑完再按顺序放出来；这次补收不是从头到尾都连着，就继续攒。
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Callable

from megent.channels.feishu.api import FeishuApi
from megent.channels.feishu.inbound import FeishuInbound, parse_raw
from megent.db import now_iso, transaction
from megent.logs import log_event

log = logging.getLogger("megent.feishu")

BACKFILL_INTERVAL_S = 60.0


class ReadPosition:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def get(self, chat_id: str) -> tuple[int, str] | None:
        r = self.conn.execute("SELECT last_create_time_ms, last_message_id FROM feishu_read_position WHERE chat_id=?",
                              (chat_id,)).fetchone()
        return (r[0], r[1]) if r else None

    def advance(self, chat_id: str, create_time_ms: int, message_id: str) -> None:
        """只往前走。调用方已经开了事务就并进去（Task 28 绑定要和卡标成已答一起提交）。"""
        with transaction(self.conn):
            cur = self.get(chat_id)
            if cur is not None and (create_time_ms, message_id) <= cur:
                return
            self.conn.execute(
                "INSERT INTO feishu_read_position (chat_id, last_create_time_ms, last_message_id, updated_at) "
                "VALUES (?,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET last_create_time_ms=excluded.last_create_time_ms,"
                " last_message_id=excluded.last_message_id, updated_at=excluded.updated_at",
                (chat_id, create_time_ms, message_id, now_iso()))


class Backfill:
    def __init__(self, api: FeishuApi, positions: ReadPosition, inbound: FeishuInbound, settings,
                 connected: Callable[[], bool] = lambda: True, reconnected: Callable[[], bool] = lambda: False):
        self.api, self.positions, self.inbound, self.settings = api, positions, inbound, settings
        self.connected, self.reconnected = connected, reconnected
        self._lock = asyncio.Lock()

    async def run(self) -> int:
        async with self._lock:
            was_connected = self.connected()

            def keep_holding() -> bool:
                # 这次补收不是"从头到尾都连着、中途也没重连"：继续攒，等紧接着的那次补收跑完再放
                return (not was_connected) or (not self.connected()) or self.reconnected()

            chat_id = self.settings.get("feishu.owner_chat_id")
            pos = self.positions.get(chat_id) if chat_id else None
            if pos is None:
                await self.inbound.release(keep_holding=keep_holding())
                return 0
            last_ms, last_id = pos
            self.inbound.hold()
            handled = 0
            try:
                page_token = None
                while True:
                    page = await self.api.list_messages(chat_id, last_ms // 1000, page_token)
                    for m in page.items:
                        if m.create_time_ms < last_ms or (m.create_time_ms == last_ms and m.message_id == last_id):
                            continue
                        if m.sender_type == "user":
                            await self.inbound.on_message(parse_raw(m), from_backfill=True)
                            handled += 1
                        # 处理完再推进；跳过的机器人消息也推进
                        self.positions.advance(chat_id, m.create_time_ms, m.message_id)
                    if not page.has_more or not page.page_token:
                        break
                    page_token = page.page_token
            finally:
                await self.inbound.release(keep_holding=keep_holding())
            return handled


async def backfill_loop(backfill: Backfill, wake: asyncio.Event, interval_s: float = BACKFILL_INTERVAL_S) -> None:
    """先等再跑：启动时长连接还没连上就不跑，等连上后被叫醒（或 60 秒兜底）。"""
    while True:
        try:
            await asyncio.wait_for(wake.wait(), interval_s)
        except TimeoutError:
            pass
        wake.clear()
        try:
            await backfill.run()
        except Exception as e:
            log_event(log, "feishu.backfill_failed", error_type=type(e).__name__)
