"""渠道协议：发件箱只通过它往外发（第 3.6 节）。"""
from __future__ import annotations

from typing import Protocol

from megent.outbox import DeliveryResult, OutboxItem


class Channel(Protocol):
    name: str

    async def deliver(self, item: OutboxItem) -> DeliveryResult:
        """用 item.attempt_uuid 发一次；不自己算、不自己换编号。"""
        ...

    async def reconcile(self, item: OutboxItem) -> DeliveryResult | None:
        """结果不明的发送：去对方那里查这一行自己发的那条。
        查到 → ok；确认没发出去 → None；查不了 → channel_down。"""
        ...
