"""渠道看管：设置里开着的渠道要一直在跑，而且任何时候最多一套（第 3.1 节）。

lark 的长连接两套同时在跑会互相弄坏（Task 25 实测），所以旧的没确认拆掉之前不建新的。
ensure / drop / reconfigure / close 都在一把锁里一个一个做。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from megent.logs import log_event

log = logging.getLogger("megent.channels")

KEEPER_INTERVAL_S = 60.0


async def _always_confirmed(_: Any) -> bool:
    return True


class ChannelKeeper:
    def __init__(self, name: str, enabled: Callable[[], bool], build: Callable[[], Awaitable[Any | None]],
                 teardown: Callable[[Any], Awaitable[bool]] | None = None,
                 alive: Callable[[Any], bool] | None = None):
        self.name, self._enabled, self._build = name, enabled, build
        self._teardown = teardown or _always_confirmed
        self._alive = alive
        self.channel: Any | None = None
        self._stale: list[Any] = []
        self._wanted = 0
        self._built: int | None = None
        self._closed = False
        self._lock = asyncio.Lock()

    def _is_enabled(self) -> bool:
        try:
            return bool(self._enabled())
        except Exception as e:
            log_event(log, "channel.enabled_check_failed", name=self.name, error_type=type(e).__name__)
            return False

    async def _tear(self, ch: Any) -> bool:
        try:
            return bool(await self._teardown(ch))
        except Exception as e:
            log_event(log, "channel.teardown_failed", name=self.name, error_type=type(e).__name__)
            return False

    async def _take_down_current(self) -> None:
        ch, self.channel, self._built = self.channel, None, None
        if ch is not None:
            await self._tear_tracked(ch)

    async def _tear_tracked(self, ch: Any) -> bool:
        """先记进 _stale 再拆，确认了才移出：拆到一半被取消，那一套也还在清单里，不会再建出第二套。"""
        if not any(x is ch for x in self._stale):
            self._stale.append(ch)
        ok = await self._tear(ch)
        if ok:
            self._stale = [x for x in self._stale if x is not ch]
        return ok

    async def _retry_stale(self) -> bool:
        """返回"上次没确认拆掉的都拆掉了"。"""
        for ch in list(self._stale):
            await self._tear_tracked(ch)
        return not self._stale

    async def ensure(self) -> bool:
        async with self._lock:
            return await self._ensure_locked()

    async def _ensure_locked(self) -> bool:
        if self._closed:
            return False
        if self.channel is not None:
            if self._alive is not None and not self._alive(self.channel):
                log_event(log, "channel.died", name=self.name)
                await self._take_down_current()
            elif not self._is_enabled() or self._built != self._wanted:
                await self._take_down_current()
        if self._stale and not await self._retry_stale():
            log_event(log, "channel.teardown_unconfirmed", name=self.name)
            return False
        if not self._is_enabled():
            return False
        if self.channel is not None:
            return True
        gen = self._wanted
        try:
            ch = await self._build()
        except Exception as e:
            log_event(log, "channel.start_failed", name=self.name, error_type=type(e).__name__)
            return False
        if ch is None:
            return False
        if not self._is_enabled() or self._wanted != gen or self._closed:
            await self._tear_tracked(ch)
            return False
        self.channel, self._built = ch, gen
        return True

    async def drop(self) -> None:
        async with self._lock:
            await self._take_down_current()
            if self._stale and not await self._retry_stale():
                log_event(log, "channel.teardown_unconfirmed", name=self.name)

    async def reconfigure(self) -> bool:
        self._wanted += 1            # 拿锁之前：正在建的那一次建完时就知道自己过期了
        return await self.ensure()

    async def close(self) -> None:
        self._closed = True
        await self.drop()

    def not_running(self) -> bool:
        return not self._closed and self._is_enabled() and self.channel is None

    async def run_forever(self, interval_s: float = KEEPER_INTERVAL_S) -> None:
        while not self._closed:
            await asyncio.sleep(interval_s)
            if self._closed:
                return
            try:
                await self.ensure()
            except Exception as e:
                log_event(log, "channel.ensure_failed", name=self.name, error_type=type(e).__name__)
