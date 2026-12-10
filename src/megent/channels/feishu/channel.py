"""飞书渠道：把发件箱的一行发到飞书（第 3.1、3.6 节）。

出错归类：只有真正影响所有消息的才算"整个渠道不通"（限流、连不上、没绑定）；
附件没了、我们自己的程序错误，只算这一条消息的问题，别的任务照常发。一律不往外抛。
"""
from __future__ import annotations

import asyncio
from contextvars import copy_context
import concurrent.futures
import json
import logging
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from megent.channels.feishu.lark_lite import FEISHU_DOMAIN, LiteDispatcher

from megent.cards import CardService, CardStatus
from megent.channels.feishu.api import CHANNEL_DOWN_CODES, FeishuApi, FeishuError, FeishuUnavailable
from megent.channels.feishu.cards import render_card, render_resolved
from megent.control.stop_record import record_stop
from megent.db import now_iso, transaction
from megent.i18n import t
from megent.logs import log_event
from megent.outbox import DeliveryResult, OutboxItem, OutboxStore, OutgoingKind, render_text

log = logging.getLogger("megent.feishu")

RECONCILE_LOOKBACK_S = 60
ON_MESSAGE_WAIT_S = 2.0      # 长连接线程等一条消息交到控制服务的上限；到点只记日志，处理照常继续
CALLBACK_WAIT_S = 2.5        # 卡片回调、菜单事件：飞书要求 3 秒内回
MENU_KEYS = ("copy_me", "my_profile", "pause_all", "continue", "stop")


class _Local(Exception):
    """第一段（本机准备内容）出的错：这条消息自己的问题。"""

    def __init__(self, cause: BaseException):
        super().__init__(type(cause).__name__)
        self.cause = cause


def _find_card_id(node: Any, card_id: str) -> bool:
    if isinstance(node, dict):
        if node.get("card_id") == card_id:
            return True
        return any(_find_card_id(v, card_id) for v in node.values())
    if isinstance(node, list):
        return any(_find_card_id(v, card_id) for v in node)
    return False


class FeishuChannel:
    name = "feishu"

    def __init__(self, api: FeishuApi, settings, cards: CardService, store: OutboxStore,
                 clock: Callable[[], float] = time.time, *, app_id: str = "",
                 app_secret_getter: Callable[[], str] = lambda: "", ws_domain: str = FEISHU_DOMAIN,
                 inbound=None, notifier=None, stop_all=None, tasks=None,
                 menu_actions: dict[str, Callable[[], Awaitable[object]]] | None = None,
                 card_image: Callable[[str], bytes | None] | None = None):
        self.api, self.settings, self.cards, self.store, self.clock = api, settings, cards, store, clock
        self.notifier, self.stop_all, self.tasks = notifier, stop_all, tasks
        self.menu_actions: dict[str, Callable[[], Awaitable[object]]] = dict(menu_actions or {})
        self.card_image = card_image
        self.background: set[asyncio.Task] = set()
        self.app_id, self.app_secret_getter, self.ws_domain, self.inbound = app_id, app_secret_getter, ws_domain, inbound
        self.loop: asyncio.AbstractEventLoop | None = None
        self.connected = False
        self.disconnected_since: float | None = time.monotonic()    # 还没连上也算断着
        self.backfill_now = asyncio.Event()
        self._ws = None
        self._ws_loop: asyncio.AbstractEventLoop | None = None
        self._ws_ready = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- 长连接（在自己的线程里跑 lark 的客户端） ----

    def _set_connected(self, v: bool) -> None:
        if v:
            self.connected, self.disconnected_since = True, None
        else:
            self.connected = False
            if self.disconnected_since is None:
                self.disconnected_since = time.monotonic()

    def _schedule_backfill(self) -> None:
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self.backfill_now.set)

    def _mark_gap(self) -> None:
        if self.inbound is not None and self.loop is not None:
            self.loop.call_soon_threadsafe(self.inbound.mark_gap)

    def _on_message_sync(self, data) -> None:
        from megent.channels.feishu.inbound import parse_event
        if self.inbound is None or self.loop is None:
            return
        fut = asyncio.run_coroutine_threadsafe(self.inbound.on_message(parse_event(data)), self.loop)
        try:
            fut.result(timeout=ON_MESSAGE_WAIT_S)
        except TimeoutError:
            log_event(log, "feishu.on_message_slow")
        except Exception as e:
            log_event(log, "feishu.on_message_error", error_type=type(e).__name__)

    # ---- 卡片回调 ----

    async def on_card_action(self, operator_open_id: str | None, value: dict) -> dict:
        owner = self.settings.get("feishu.owner_open_id")
        if not owner or operator_open_id != owner:
            log_event(log, "feishu.card_ignored")
            return {}
        card_id = value.get("card_id")
        r = await self.cards.answer(card_id, value.get("option"), via="feishu")
        card = self.cards.get(card_id)
        if r.accepted:
            if card.status is CardStatus.VOID:
                text = render_text(card.prompt)
                toast = {"type": "info", "content": text}
            else:
                text = t("card.resolved_in.feishu")
                toast = {"type": "success", "content": text}
        else:
            via = r.already_via or "void"
            text = t("card.already_handled") if via == "void" else t(f"card.resolved_in.{via}")
            toast = {"type": "info", "content": t("card.already_handled")}
        return {"toast": toast, "card": {"type": "raw", "data": render_resolved(card, text)}}

    def _on_card_sync(self, data):
        from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse
        ev = data.event
        operator = ev.operator.open_id if ev.operator is not None else None
        value = (ev.action.value if ev.action is not None else None) or {}
        fut = asyncio.run_coroutine_threadsafe(self.on_card_action(operator, value), self.loop)
        try:
            result = fut.result(timeout=CALLBACK_WAIT_S)
        except concurrent.futures.TimeoutError:
            # 不改卡片；后台那次回答照常做完，飞书那张卡由同一事务里存下的卡片更新改过来（Task 20）
            log_event(log, "feishu.card_slow")
            result = {}
        except Exception as e:
            log_event(log, "feishu.card_failed", error_type=type(e).__name__)
            result = {}
        return P2CardActionTriggerResponse(result)

    # ---- 机器人菜单 ----

    async def on_menu(self, operator_open_id: str | None, event_key: str, event_ms: int | None = None,
                      event_id: str | None = None) -> None:
        owner = self.settings.get("feishu.owner_open_id")
        if not owner or operator_open_id != owner:
            log_event(log, "feishu.menu_ignored")
            return
        rid = oid = action = None
        conn = self.store.conn
        # 落库：去重记录、停止请求（或"还没开放"的回复）一起提交；中间不 await
        with transaction(conn):
            if event_id is not None:
                cur = conn.execute("INSERT OR IGNORE INTO inbound_seen (channel, external_id, received_at) "
                                   "VALUES ('feishu_menu', ?, ?)", (event_id, now_iso()))
                if cur.rowcount == 0:
                    log_event(log, "feishu.menu_duplicate")
                    return
            if event_key == "stop":
                rid = record_stop(self.tasks, "feishu", feishu_ms=event_ms)
            elif event_key in self.menu_actions:        # "复制我"、"我的档案"（Task 27）
                action = self.menu_actions[event_key]
            elif event_key in MENU_KEYS:
                oid = self.notifier.enqueue(None, OutgoingKind.TEXT, {"text_key": "menu.not_yet", "params": {}})
            else:
                log_event(log, "feishu.menu_unknown_key")
        # 提交之后：慢的部分放到后台
        if rid is not None:
            self._in_background(self.stop_all("feishu", rid))
        elif action is not None:
            log_event(log, "feishu.menu_action", key=event_key)
            self._in_background(action())
        elif oid is not None:
            self._in_background(self.notifier.announce(oid))

    def _in_background(self, coro) -> None:
        task = asyncio.ensure_future(coro)
        self.background.add(task)

        def done(t: asyncio.Task) -> None:
            self.background.discard(t)
            if not t.cancelled() and t.exception() is not None:
                log_event(log, "feishu.menu_failed", error_type=type(t.exception()).__name__)

        task.add_done_callback(done)

    def _on_menu_sync(self, data) -> None:
        """等 on_menu 落库了再回飞书；没确认落库就往外抛，SDK 回 500，飞书会重推。"""
        ev, header = data.event, getattr(data, "header", None)
        operator = ev.operator.operator_id.open_id if ev.operator is not None and ev.operator.operator_id else None
        try:
            event_ms = int(header.create_time)
        except (AttributeError, TypeError, ValueError):
            event_ms = None
            log_event(log, "feishu.menu_no_time")
        event_id = getattr(header, "event_id", None) if header is not None else None
        fut = asyncio.run_coroutine_threadsafe(self.on_menu(operator, ev.event_key, event_ms, event_id), self.loop)
        try:
            fut.result(timeout=CALLBACK_WAIT_S)
        except concurrent.futures.TimeoutError:
            log_event(log, "feishu.menu_slow")
            raise
        except Exception as e:
            log_event(log, "feishu.menu_failed", error_type=type(e).__name__)
            raise

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        if self.inbound is not None:
            self.inbound.mark_gap()       # 连上之前就开始攒：等连上后的那次补收跑完再放
        context = copy_context()
        self._thread = threading.Thread(target=context.run, args=(self._ws_thread,), name="feishu-ws", daemon=True)
        self._thread.start()

    def _ws_thread(self) -> None:
        import lark_oapi.ws.client as wsc
        # lark 的 ws/client.py 导入时把模块级 loop 绑到了当时线程的事件循环上：线程里先换掉
        wsc.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(wsc.loop)
        self._ws_loop = wsc.loop          # stop() 用自己这一份：模块级的 wsc.loop 下一套连接会再换掉
        try:
            handler = (LiteDispatcher.builder("", "")
                       .register_p2_im_message_receive_v1(self._on_message_sync)
                       .register_p2_card_action_trigger(self._on_card_sync)          # Task 27
                       .register_p2_application_bot_menu_v6(self._on_menu_sync)      # Task 27
                       .build())
            self._ws = wsc.Client(self.app_id, self.app_secret_getter(), event_handler=handler,
                                      domain=self.ws_domain)
            self._ws.on_reconnecting = lambda: (self._set_connected(False), self._mark_gap())
            real_connect = self._ws._connect      # 第一次连上和每次重连成功都经过它（内部名字，升级时核对）

            async def connect_and_mark():
                await real_connect()
                if self._ws._conn is not None:
                    self._set_connected(True)
                    self._schedule_backfill()

            self._ws._connect = connect_and_mark
        finally:
            self._ws_ready.set()
        try:
            self._ws.start()
        except Exception as e:            # stop() 停掉事件循环时，start() 抛 RuntimeError
            log_event(log, "feishu.ws_exit", error_type=type(e).__name__)
        finally:
            self._set_connected(False)
            self._close_ws_loop()

    def _close_ws_loop(self) -> None:
        """线程结束前：关掉还开着的连接（stop 时可能正好重连上了一条）、取消剩下的协程、关掉事件循环。"""
        loop = self._ws_loop
        try:
            conn = getattr(self._ws, "_conn", None)
            if conn is not None:
                loop.run_until_complete(asyncio.wait_for(conn.close(), 2.0))
                self._ws._conn = None
            pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
            for t in pending:
                t.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        except Exception as e:
            log_event(log, "feishu.ws_close_failed", error_type=type(e).__name__)
        finally:
            loop.close()

    async def stop(self, timeout_s: float = 5.0) -> bool:
        """停掉长连接，确认线程已经结束才返回 True。_auto_reconnect、_disconnect 是 lark-oapi 1.7.5 的内部名字。"""
        if self._thread is None or not self._thread.is_alive():
            return True
        if not await asyncio.to_thread(self._ws_ready.wait, timeout_s):
            return False
        if self._ws is not None:
            self._ws._auto_reconnect = False                 # 断开以后不再自己重连
            try:
                fut = asyncio.run_coroutine_threadsafe(self._ws._disconnect(), self._ws_loop)
                await asyncio.wait_for(asyncio.wrap_future(fut), timeout_s)
            except Exception as e:
                log_event(log, "feishu.ws_disconnect_failed", error_type=type(e).__name__)
        self._ws_loop.call_soon_threadsafe(self._ws_loop.stop)
        await asyncio.to_thread(self._thread.join, timeout_s)
        return not self._thread.is_alive()

    # ---- 发 ----

    async def deliver(self, item: OutboxItem) -> DeliveryResult:
        owner = self.settings.get("feishu.owner_open_id")
        if not owner:
            return DeliveryResult(ok=False, error="not_bound", channel_down=True)
        try:
            if item.kind is OutgoingKind.CARD_UPDATE:
                return await self._update_card(item)
            payload = await self._payload(item)
            message_id = await self.api.send(owner, payload["msg_type"], payload["content"], uuid=item.attempt_uuid)
            return DeliveryResult(ok=True, external_id=message_id)
        except _Local as e:
            return DeliveryResult(ok=False, error=f"local:{type(e.cause).__name__}")
        except FeishuError as e:
            return DeliveryResult(ok=False, permanent=e.permanent, error=f"feishu:{e.code}",
                                  channel_down=e.code in CHANNEL_DOWN_CODES)
        except FeishuUnavailable as e:
            return DeliveryResult(ok=False, error=f"unavailable:{e.reason}", channel_down=True)
        except TimeoutError:
            return DeliveryResult(ok=False, error="network", channel_down=True)
        except Exception as e:
            log_event(log, "feishu.deliver_unexpected", error_type=type(e).__name__)
            return DeliveryResult(ok=False, error=f"unexpected:{type(e).__name__}")

    async def _update_card(self, item: OutboxItem) -> DeliveryResult:
        card_id = item.body["card_id"]
        message_id = self.cards.rendering(card_id, "feishu")
        if message_id is None:
            return DeliveryResult(ok=False, permanent=True, error="no_rendering")
        try:
            content = render_resolved(self.cards.get(card_id), render_text(item.body))
        except Exception as e:
            raise _Local(e) from None
        await self.api.patch(message_id, content)
        return DeliveryResult(ok=True, external_id=None)   # 消息编号已经记在 CARD 那一行上

    async def _payload(self, item: OutboxItem) -> dict:
        """第一段在本机准备（出错算这一条的问题）；文件要先上传，拿到 file_key 才存。"""
        if item.sent_payload is not None:
            return item.sent_payload
        if item.kind is OutgoingKind.FILE:
            try:
                name = item.body["name"]
                data = Path(item.body["path"]).read_bytes()
            except Exception as e:
                raise _Local(e) from None
            key = await self.api.upload_file(name, data)
            payload = {"msg_type": "file", "content": {"file_key": key}}
        else:
            try:
                if item.kind is OutgoingKind.TEXT:
                    payload = {"msg_type": "text", "content": {"text": render_text(item.body)}}
                else:   # CARD
                    card = self.cards.get(item.body["card_id"])
                    image_key: str | None = None
                    if (
                        card.kind in ("computer_act", "computer_upload")
                        and card.data.get("image")
                        and self.card_image is not None
                    ):
                        try:
                            raw = self.card_image(card.id)
                            if raw:
                                image_key = await self.api.upload_image(raw)
                        except Exception as exc:
                            log_event(log, "feishu.card_image_failed", card_id=card.id, error_type=type(exc).__name__)
                    payload = {"msg_type": "interactive", "content": render_card(card, image_key)}
            except Exception as e:
                raise _Local(e) from None
        return self.store.save_payload(item.id, payload)

    # ---- 结果不明时核对 ----

    async def reconcile(self, item: OutboxItem) -> DeliveryResult | None:
        if item.kind is OutgoingKind.CARD_UPDATE or item.sent_payload is None:
            return None
        sent = item.sent_payload
        try:
            messages = []
            chat_id = self.settings.get("feishu.owner_chat_id")
            start = int(item.first_attempt_at or self.clock()) - RECONCILE_LOOKBACK_S
            page_token = None
            while True:
                page = await self.api.list_messages(chat_id, start, page_token)
                messages.extend(page.items)
                if not page.has_more:
                    break
                if not page.page_token:     # 说还有下一页却没给编号：没翻完，不能下"没发出去"的结论
                    raise FeishuUnavailable("list:no_page_token")
                page_token = page.page_token
        except Exception as e:
            log_event(log, "feishu.reconcile_unreachable", error_type=type(e).__name__)
            return DeliveryResult(ok=False, error="network", channel_down=True)

        try:
            return self._match(item, sent, messages)
        except Exception as e:      # 不往外抛：会卡住整个发送循环。按"查不了"等下次
            log_event(log, "feishu.reconcile_error", error_type=type(e).__name__)
            return DeliveryResult(ok=False, error=f"reconcile:{type(e).__name__}", channel_down=True)

    def _match(self, item: OutboxItem, sent: dict, messages: list) -> DeliveryResult | None:
        messages.sort(key=lambda m: m.create_time_ms)
        for m in messages:
            if (m.sender_type != "app" or m.msg_type != sent["msg_type"]
                    or self.store.is_claimed("feishu", m.message_id)):
                continue
            try:
                content = json.loads(m.content)
            except (TypeError, ValueError):
                content = None
            if sent["msg_type"] == "interactive":
                if not isinstance(content, dict) or "schema" not in content:
                    log_event(log, "feishu.reconcile_card_format", message_id=m.message_id)
                    return DeliveryResult(ok=False, error="reconcile:card_format", channel_down=True)
                if _find_card_id(content, item.body["card_id"]):
                    return DeliveryResult(ok=True, external_id=m.message_id)
            elif sent["msg_type"] == "file":
                if isinstance(content, dict) and content.get("file_key") == sent["content"]["file_key"]:
                    return DeliveryResult(ok=True, external_id=m.message_id)
            elif sent["msg_type"] == "text":
                if isinstance(content, dict) and content.get("text") == sent["content"]["text"]:
                    return DeliveryResult(ok=True, external_id=m.message_id)
        return None
