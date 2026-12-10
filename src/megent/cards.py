"""卡片：先答先得，跨渠道同步更新（第 3.1 节）。

阶段 0 只有测试卡和绑定卡；问题卡（阶段 2）、审批卡（阶段 3）也用这一套。
"""
from __future__ import annotations

import inspect
import json
import secrets
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum

from megent.db import now_iso, transaction
from megent.i18n import t
from megent.outbox import Notifier, OutboxItem, OutgoingKind, render_text


FREE_TEXT = "__text__"      # 打字回答：option_id 用它，答案文字走 text 参数（只有 data.free_text 的卡收）


def new_card_id() -> str:
    return "c_" + secrets.token_hex(6)


@dataclass(frozen=True)
class CardOption:
    id: str
    label_key: str | None = None
    label: str | None = None

    def __post_init__(self):
        if (self.label_key is None) == (self.label is None):
            raise ValueError("label_key 和 label 两个只给一个")

    def to_json(self) -> dict:
        d: dict = {"id": self.id}
        if self.label_key is not None:
            d["label_key"] = self.label_key
        else:
            d["label"] = self.label
        return d

    def text(self) -> str:
        return t(self.label_key) if self.label_key is not None else self.label


class CardStatus(StrEnum):
    OPEN = "open"
    ANSWERED = "answered"
    VOID = "void"


@dataclass(frozen=True)
class Card:
    id: str
    task_id: str | None
    kind: str
    prompt: dict
    options: list[CardOption]
    status: CardStatus
    answered_via: str | None
    answer: str | None
    data: dict = field(default_factory=dict)


@dataclass(frozen=True)
class AnswerResult:
    accepted: bool
    already_via: str | None = None


_COLS = "id, task_id, kind, prompt, options, status, answered_via, answer, data"


def _card(r) -> Card:
    return Card(id=r[0], task_id=r[1], kind=r[2], prompt=json.loads(r[3]),
                options=[CardOption(**o) for o in json.loads(r[4])], status=CardStatus(r[5]),
                answered_via=r[6], answer=r[7], data=json.loads(r[8]))


class CardService:
    def __init__(self, conn: sqlite3.Connection, notifier: Notifier,
                 push: Callable[[str, dict], Awaitable[None]]):
        self.conn = conn
        self.notifier = notifier
        self.push = push
        self._handlers: dict[str, tuple[Callable[[Card, str], list[int]],
                                        Callable[[Card, str], Awaitable[None] | None] | None]] = {}
        notifier.card_view = self.client_view      # 推送里的卡和 chat.list、首页里的一样

    # ---- 读 ----
    def get(self, card_id: str) -> Card:
        r = self.conn.execute(f"SELECT {_COLS} FROM cards WHERE id = ?", (card_id,)).fetchone()
        if r is None:
            raise KeyError(card_id)
        return _card(r)

    def is_open(self, card_id: str) -> bool:
        r = self.conn.execute("SELECT status FROM cards WHERE id = ?", (card_id,)).fetchone()
        return r is not None and r[0] == CardStatus.OPEN

    def open_cards(self) -> list[Card]:
        return [_card(r) for r in self.conn.execute(
            f"SELECT {_COLS} FROM cards WHERE status = 'open' ORDER BY created_at, rowid")]

    def client_view(self, card_id: str) -> dict | None:
        try:
            c = self.get(card_id)
        except KeyError:
            return None
        examples = c.data.get("examples") if "examples" in c.data else c.prompt.get("examples")
        return {
            "card_id": c.id,
            "kind": c.kind,
            "task_id": c.task_id,
            "prompt": render_text(c.prompt),
            "options": [{"id": o.id, "label": o.text()} for o in c.options],
            "status": str(c.status),
            "answered_via": c.answered_via,
            "free_text": bool(c.data.get("free_text")),
            "action_id": c.data.get("action_id"),
            "examples": list(examples) if examples is not None else None,
            "draft": c.data.get("draft"),
        }

    # ---- 渲染记录 ----
    def record_rendering(self, card_id: str, channel: str, external_message_id: str) -> None:
        with transaction(self.conn):
            self.conn.execute(
                "INSERT OR REPLACE INTO card_renderings (card_id, channel, external_message_id) VALUES (?, ?, ?)",
                (card_id, channel, external_message_id))

    def rendering(self, card_id: str, channel: str) -> str | None:
        r = self.conn.execute("SELECT external_message_id FROM card_renderings WHERE card_id = ? AND channel = ?",
                              (card_id, channel)).fetchone()
        return r[0] if r else None

    # ---- 写 ----
    async def create(self, task_id: str | None, kind: str, prompt: dict, options: list[CardOption],
                     channels: list[str] | None = None, data: dict | None = None,
                     card_id: str | None = None, *, purpose: str | None = None) -> str:
        cid, oid = self.create_in_txn(task_id, kind, prompt, options, channels, data, card_id, purpose=purpose)
        await self.notifier.announce(oid)
        await self.push("home.changed", {})
        return cid

    def create_in_txn(self, task_id: str | None, kind: str, prompt: dict, options: list[CardOption],
                      channels: list[str] | None = None, data: dict | None = None,
                      card_id: str | None = None, *, purpose: str | None = None) -> tuple[str, int]:
        """create 的同步部分：写卡片、登记发件箱，返回 (卡片编号, outgoing 编号)。调用方已开事务就并进去。
        提交之后由调用方 notifier.announce(outgoing 编号)，再推 home.changed。"""
        cid = card_id or new_card_id()
        red = self.notifier.redactor
        prompt = red.redact_obj(prompt)
        opts = []
        for o in options:
            d = o.to_json()
            if "label" in d:
                d["label"] = red.redact_obj(d["label"])
            opts.append(d)
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO cards (id, task_id, kind, prompt, options, status, data, created_at)"
                " VALUES (?, ?, ?, ?, ?, 'open', ?, ?)",
                (cid, task_id, kind, json.dumps(prompt, ensure_ascii=False), json.dumps(opts, ensure_ascii=False),
                 json.dumps(data or {}, ensure_ascii=False), now_iso()))
            oid = self.notifier.enqueue(task_id, OutgoingKind.CARD, {"card_id": cid},
                                        channels=channels, purpose=purpose)
        return cid, oid

    def on_answer(self, kind: str, in_txn: Callable[[Card, str], list[int]],
                  after_commit: Callable[[Card, str], Awaitable[None] | None] | None = None) -> None:
        self._handlers[kind] = (in_txn, after_commit)

    async def answer(self, card_id: str, option_id: str, via: str, text: str | None = None) -> AnswerResult:
        result, oids = self.answer_in_txn(card_id, option_id, via, text)
        if result.accepted:
            for oid in oids:
                await self.notifier.announce(oid)
            await self.announce_answer(card_id, option_id)
        return result

    async def announce_answer(self, card_id: str, option_id: str) -> None:
        card = self.get(card_id)
        via = None if card.status is CardStatus.VOID else card.answered_via
        await self.push("card.updated", {"card_id": card_id, "status": card.status.value, "answered_via": via})
        handler = self._handlers.get(card.kind)
        if handler and handler[1]:
            completion = handler[1](card, option_id)
            if inspect.isawaitable(completion):
                await completion

    def answer_in_txn(self, card_id: str, option_id: str, via: str, text: str | None = None):
        """Commit the choice together with the caller's inbound receipt or enclosing card."""
        card = self.get(card_id)
        stored = option_id
        if option_id == FREE_TEXT:
            if not card.data.get("free_text"):
                raise ValueError("this card does not take typed answers")
            if text is None or not text.strip():
                raise ValueError("typed answer is empty")
            stored = self.notifier.redactor.redact_obj(text)
        elif option_id not in {o.id for o in card.options}:
            raise ValueError(f"unknown option {option_id!r}")
        handler = self._handlers.get(card.kind)
        oids: list[int] = []
        # 第 1 段：一个事务，同步代码，中间不 await
        with transaction(self.conn):
            cur = self.conn.execute(
                "UPDATE cards SET status='answered', answered_via=?, answer=?, answered_at=?"
                " WHERE id=? AND status='open'", (via, stored, now_iso(), card_id))
            if cur.rowcount == 0:
                row = self.conn.execute("SELECT answered_via FROM cards WHERE id = ?", (card_id,)).fetchone()
                return AnswerResult(False, (row[0] if row else None) or "void"), []
            channels = [r[0] for r in self.conn.execute(
                "SELECT channel FROM card_renderings WHERE card_id = ? ORDER BY channel", (card_id,))]
            for ch in channels:     # 包括作答的那个渠道：回调没回上、中途崩溃，发件箱都会把那张卡改过来
                oids.append(self.notifier.enqueue(
                    card.task_id, OutgoingKind.CARD_UPDATE,
                    {"card_id": card_id, "text_key": f"card.resolved_in.{via}"}, channels=[ch]))
            answered = self.get(card_id)
            if handler is not None:
                oids.extend(handler[0](answered, option_id))
        return AnswerResult(True, None), oids

    async def _void(self, ids: list[str]) -> int:
        for cid in ids:
            await self.push("card.updated", {"card_id": cid, "status": "void", "answered_via": None})
        return len(ids)

    async def void_for_task(self, task_id: str) -> int:
        return await self._void(self._void_where("task_id = ?", (task_id,)))

    async def void_kind(self, kind: str) -> int:
        return await self._void(self._void_where("kind = ?", (kind,)))

    async def void_ids(self, ids: list[str]) -> int:
        return await self._void(self.void_ids_in_txn(ids))

    def void_ids_in_txn(self, ids: list[str]) -> list[str]:
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        return self._void_where(f"id IN ({placeholders})", tuple(ids))

    def void_kinds_in_txn(self, kinds: tuple[str, ...]) -> list[str]:
        if not kinds:
            return []
        placeholders = ",".join("?" for _ in kinds)
        return self._void_where(f"kind IN ({placeholders})", kinds)

    async def announce_void(self, ids: list[str]) -> int:
        return await self._void(ids)

    def _void_where(self, cond: str, args: tuple) -> list[str]:
        with transaction(self.conn):
            ids = [r[0] for r in self.conn.execute(f"SELECT id FROM cards WHERE status='open' AND {cond}", args)]
            for cid in ids:
                self.conn.execute("UPDATE cards SET status='void' WHERE id=?", (cid,))
        return ids

    def void_with_prompt_in_txn(self, card_id: str, prompt: dict) -> int:
        """Void a card (open or just answered in the current txn), replace its prompt, drop pending
        card.resolved_in.* updates, and enqueue an updated card_update carrying the new prompt."""
        card = self.get(card_id)
        red_prompt = self.notifier.redactor.redact_obj(prompt)
        with transaction(self.conn):
            cur = self.conn.execute(
                "UPDATE cards SET status='void', prompt=?, answered_via=NULL"
                " WHERE id=? AND status IN ('open', 'answered')",
                (json.dumps(red_prompt, ensure_ascii=False), card_id),
            )
            if cur.rowcount == 0:
                raise ValueError(f"card {card_id} cannot be voided from {card.status}")
            resolved_oids = [
                r[0] for r in self.conn.execute(
                    "SELECT id FROM outgoing"
                    " WHERE kind='card_update'"
                    "   AND json_extract(body, '$.card_id')=?"
                    "   AND json_extract(body, '$.text_key') LIKE 'card.resolved_in.%'"
                    "   AND NOT EXISTS (SELECT 1 FROM outbox WHERE outgoing_id = outgoing.id AND status != 'pending')",
                    (card_id,),
                )
            ]
            if resolved_oids:
                placeholders = ",".join("?" for _ in resolved_oids)
                self.conn.execute(f"DELETE FROM outbox WHERE outgoing_id IN ({placeholders})", tuple(resolved_oids))
                self.conn.execute(f"DELETE FROM outgoing WHERE id IN ({placeholders})", tuple(resolved_oids))
            channels = [r[0] for r in self.conn.execute(
                "SELECT channel FROM card_renderings WHERE card_id = ? ORDER BY channel", (card_id,))]
            body = {"card_id": card_id, **red_prompt}
            return self.notifier.enqueue(card.task_id, OutgoingKind.CARD_UPDATE, body, channels=channels)


def is_still_valid(cards: CardService) -> Callable[[OutboxItem], bool]:
    def check(item: OutboxItem) -> bool:
        return item.kind is not OutgoingKind.CARD or cards.is_open(item.body["card_id"])
    return check


def on_sent_recorder(cards: CardService, channel_name: str) -> Callable[[OutboxItem, str | None], None]:
    def record(item: OutboxItem, external_id: str | None) -> None:
        if item.kind is not OutgoingKind.CARD or external_id is None:
            return
        cid = item.body["card_id"]
        cards.record_rendering(cid, channel_name, external_id)
        # 登记完马上再看一眼：发送期间已被别处答掉的，由这里补更新（同步代码，不夹 await）
        card = cards.get(cid)
        if card.status is CardStatus.ANSWERED and card.answered_via != channel_name:
            cards.notifier.enqueue(card.task_id, OutgoingKind.CARD_UPDATE,
                                   {"card_id": cid, "text_key": f"card.resolved_in.{card.answered_via}"},
                                   channels=[channel_name])
            cards.notifier.wakeup.set()
    return record
