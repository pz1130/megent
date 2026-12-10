"""绑定飞书账号（第 3.1 节"只认你"；拿 open_id 的做法是补的）。

客户端点"绑定飞书账号"后，10 分钟内给机器人发的第一条单聊，在客户端出一张"这是你发的吗"的卡，
点"是我"才记下。每张卡把它自己的候选账号、轮次、有效期写在卡的 data 里：点旧卡绑不上新候选，
重启后 self.round 是空的，任何旧卡都核对不过。
"""
from __future__ import annotations

import logging
import secrets
import time
from collections.abc import Callable

from megent.cards import Card, CardOption, CardService, new_card_id
from megent.channels.feishu.backfill import ReadPosition
from megent.channels.feishu.inbound import ParsedMessage
from megent.logs import log_event
from megent.outbox import Notifier, OutgoingKind

log = logging.getLogger("megent.feishu")

BINDING_WINDOW_S = 600
KIND = "binding"


class Binding:
    def __init__(self, settings, notifier: Notifier, cards: CardService, positions: ReadPosition,
                 clock: Callable[[], float] = time.time):
        self.settings, self.notifier, self.cards, self.positions, self.clock = settings, notifier, cards, positions, clock
        self.round: str | None = None
        self.deadline: float | None = None
        self.pending_card: str | None = None
        self._decided: tuple[str, str] | None = None
        cards.on_answer(KIND, self._answer_in_txn, after_commit=self._after_answer)

    def _window_open(self) -> bool:
        return self.deadline is not None and self.clock() <= self.deadline

    async def begin(self) -> float:
        # 先关掉旧窗口再 await：作废旧卡、等推送的时候来的消息不能用旧轮次造卡
        self.round, self.pending_card, self.deadline = None, None, None
        await self.cards.void_kind(KIND)                     # 以前留下的绑定卡全部作废
        self.round = secrets.token_hex(8)
        self.deadline = self.clock() + BINDING_WINDOW_S
        await self.notifier.say(None, OutgoingKind.TEXT, {"text_key": "binding.started", "params": {}}, channels=[])
        return self.deadline

    def active(self) -> bool:
        return self._window_open() and self.pending_card is None

    async def offer(self, m: ParsedMessage) -> None:
        if not self.active() or m.chat_type != "p2p" or m.sender_type != "user" or not m.sender_open_id:
            return
        # 先脱敏再截 30 个字：先截的话，跨在第 30 个字上的 key 只剩半截，再脱敏就认不出来
        text = self.notifier.redactor.redact(m.text).text[:30]
        data = {"round": self.round, "open_id": m.sender_open_id, "chat_id": m.chat_id,
                "create_time_ms": m.create_time_ms, "message_id": m.message_id,
                "expires_at": self.clock() + BINDING_WINDOW_S}
        # 先登记、再让卡可见：卡一写进库就可能被点
        cid = new_card_id()
        self.pending_card = cid
        try:
            await self.cards.create(None, KIND, {"text_key": "binding.is_this_you", "params": {"text": text}},
                                    [CardOption("yes", label_key="binding.yes"), CardOption("no", label_key="binding.no")],
                                    channels=[], data=data, card_id=cid)
        except BaseException:
            if self.pending_card == cid:
                self.pending_card = None
            raise
        # create 返回后不再改任何状态：这期间用户可能已经点了、绑定已经做完

    def _answer_in_txn(self, card: Card, option: str) -> list[int]:
        """和"卡标成已答"在同一个事务里；同步，不 await。"""
        self._decided = None
        d = card.data
        if card.id != self.pending_card or d.get("round") != self.round or self.clock() > d.get("expires_at", 0):
            log_event(log, "binding.stale_card", card_id=card.id)
            return []
        oids: list[int] = []
        if option == "yes":
            # 一律用卡自己 data 里的账号，不用内存里"当前的候选"
            self.settings.set("feishu.owner_open_id", d["open_id"])
            self.settings.set("feishu.owner_chat_id", d["chat_id"])
            self.positions.advance(d["chat_id"], d["create_time_ms"], d["message_id"])
            oids.append(self.notifier.enqueue(None, OutgoingKind.TEXT, {"text_key": "binding.done", "params": {}}))
        self._decided = (card.id, option)
        return oids

    def _after_answer(self, card: Card, option: str) -> None:
        # 提交到这里之间有 await：这期间又点了"绑定"就是新的一轮，不能去动它
        if self._decided != (card.id, option) or card.data.get("round") != self.round:
            return
        self._decided = None
        if option == "yes":
            self.deadline = None
            self.round = None
        self.pending_card = None                              # "no"：窗口没过期就继续等
