"""飞书开放平台接口封装（第 3.1 节）。

令牌我们自己异步取：lark-oapi 1.7.5 的"异步"方法在令牌没缓存时用 requests 同步去取，会卡住整个事件循环。
客户端开 enable_set_token(True)，SDK 只用 RequestOption 里给的令牌。
SDK 和网络的各种异常一律转成 FeishuUnavailable（飞书这会儿连不上），业务返回码转成 FeishuError。
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

import httpx
from megent.channels.feishu.lark_lite import FEISHU_DOMAIN, LogLevel, RequestOption, im_client
from lark_oapi.api.im.v1 import (CreateFileRequest, CreateFileRequestBody, CreateImageRequest,
                                 CreateImageRequestBody, CreateMessageRequest, CreateMessageRequestBody,
                                 GetMessageResourceRequest, ListMessageRequest, PatchMessageRequest,
                                 PatchMessageRequestBody)

from megent.logs import log_event

log = logging.getLogger("megent.feishu")

# "这条请求本身不对、重试也不会好"。2026-11-12 本机实测：230001（请求参数不对）——换了飞书应用后，
# 新应用去改旧应用发的卡片就回这个，原来当成临时失败无限重试、首页一直报"连续 3 次没发出去"
PERMANENT_CODES: set[int] = {230001}
CHANNEL_DOWN_CODES: set[int] = {99991400}    # "整个应用暂时发不了"（限流等），Task 27 实测时补
TOKEN_INVALID_CODES: set[int] = {99991663}   # "令牌无效或过期"，Task 27 实测时核对
TOKEN_REFRESH_EARLY_S = 600                  # 提前 10 分钟换新的，和 SDK 一样
LIST_PAGE_SIZE = 50


class FeishuError(Exception):
    def __init__(self, code: int, msg: str, permanent: bool = False):
        super().__init__(f"feishu {code}: {msg}")
        self.code, self.msg, self.permanent = code, msg, permanent


class FeishuUnavailable(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class RawMessage:
    message_id: str
    chat_id: str
    create_time_ms: int
    sender_open_id: str | None
    sender_type: str
    msg_type: str
    content: str
    parent_id: str | None = None


@dataclass(frozen=True)
class Page:
    items: list[RawMessage]
    page_token: str | None
    has_more: bool


async def _httpx_post(url: str, payload: dict) -> dict:
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.post(url, json=payload)
        return r.json()


class TenantToken:
    def __init__(self, app_id: str, secret_getter: Callable[[], str], domain: str = FEISHU_DOMAIN,
                 post: Callable[[str, dict], Awaitable[dict]] = _httpx_post, clock: Callable[[], float] = time.time):
        self.app_id, self._secret_getter, self.domain = app_id, secret_getter, domain
        self._post, self._clock = post, clock
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    def _cached(self) -> str | None:
        if self._token is not None and self._clock() < self._expires_at:
            return self._token
        return None

    async def get(self) -> str:
        tok = self._cached()
        if tok is not None:
            return tok
        async with self._lock:
            tok = self._cached()
            if tok is not None:
                return tok
            url = f"{self.domain}/open-apis/auth/v3/tenant_access_token/internal"
            try:
                resp = await self._post(url, {"app_id": self.app_id, "app_secret": self._secret_getter()})
            except Exception as e:            # 网络、不是 JSON……都算连不上；不带 App Secret
                raise FeishuUnavailable(f"token:{type(e).__name__}") from None
            code = resp.get("code") if isinstance(resp, dict) else None
            if code != 0 or not resp.get("tenant_access_token"):
                raise FeishuUnavailable(f"token:{code}")
            self._token = resp["tenant_access_token"]
            self._expires_at = self._clock() + int(resp.get("expire", 0)) - TOKEN_REFRESH_EARLY_S
            return self._token

    def invalidate(self) -> None:
        self._token = None
        self._expires_at = 0.0


class FeishuApi(Protocol):
    async def send(self, receive_open_id: str, msg_type: str, content: dict, uuid: str) -> str: ...
    async def patch(self, message_id: str, content: dict) -> None: ...
    async def list_messages(self, chat_id: str, start_time_s: int, page_token: str | None) -> Page: ...
    async def download(self, message_id: str, file_key: str) -> bytes: ...
    async def upload_file(self, name: str, data: bytes) -> str: ...
    async def upload_image(self, data: bytes) -> str: ...


class LarkFeishuApi:
    def __init__(self, app_id: str, app_secret_getter: Callable[[], str], token: TenantToken | None = None,
                 domain: str = FEISHU_DOMAIN):
        self.token = token or TenantToken(app_id, app_secret_getter, domain)
        # enable_set_token(True) 不能省：SDK 只用 RequestOption 里的令牌，不再同步去取
        self.client = im_client(app_id, domain, LogLevel.ERROR)

    async def _call(self, fn: Callable[[Any], Awaitable[Any]], parse: Callable[[Any], Any] = lambda r: None) -> Any:
        """parse 读成功的返回；读的时候出错（缺字段等）也算"飞书这会儿连不上"。"""
        for round_ in range(2):
            opt = RequestOption.builder().tenant_access_token(await self.token.get()).build()
            try:
                resp = await fn(opt)
            except (FeishuError, FeishuUnavailable):
                raise
            except Exception as e:
                log_event(log, "feishu.api_error", error_type=type(e).__name__)
                raise FeishuUnavailable(type(e).__name__) from None
            if resp.success():
                try:
                    return parse(resp)
                except Exception as e:
                    log_event(log, "feishu.api_error", error_type=f"bad_response:{type(e).__name__}")
                    raise FeishuUnavailable("bad_response") from None
            if resp.code is None:           # 返回的不是飞书的 JSON（例如网关的错误页）
                log_event(log, "feishu.api_error", error_type="bad_response")
                raise FeishuUnavailable("bad_response")
            if resp.code in TOKEN_INVALID_CODES and round_ == 0:
                self.token.invalidate()
                continue
            raise FeishuError(resp.code, resp.msg or "", resp.code in PERMANENT_CODES)
        raise AssertionError("unreachable")

    async def send(self, receive_open_id: str, msg_type: str, content: dict, uuid: str) -> str:
        req = (CreateMessageRequest.builder().receive_id_type("open_id")
               .request_body(CreateMessageRequestBody.builder().receive_id(receive_open_id).msg_type(msg_type)
                             .content(json.dumps(content, ensure_ascii=False)).uuid(uuid).build())
               .build())
        return await self._call(lambda opt: self.client.im.v1.message.acreate(req, opt),
                                lambda r: r.data.message_id)

    async def patch(self, message_id: str, content: dict) -> None:
        req = (PatchMessageRequest.builder().message_id(message_id)
               .request_body(PatchMessageRequestBody.builder()
                             .content(json.dumps(content, ensure_ascii=False)).build())
               .build())
        await self._call(lambda opt: self.client.im.v1.message.apatch(req, opt))

    async def list_messages(self, chat_id: str, start_time_s: int, page_token: str | None) -> Page:
        b = (ListMessageRequest.builder().container_id_type("chat").container_id(chat_id)
             .start_time(str(start_time_s)).sort_type("ByCreateTimeAsc").page_size(LIST_PAGE_SIZE)
             .card_msg_content_type("user_card_content"))     # 要发送时的原始卡片 JSON（按钮回调里的 card_id）
        if page_token:
            b = b.page_token(page_token)
        req = b.build()
        return await self._call(lambda opt: self.client.im.v1.message.alist(req, opt), self._parse_page)

    @staticmethod
    def _parse_page(resp) -> Page:
        items = []
        for m in resp.data.items or []:
            sender = m.sender
            open_id = sender.id if sender is not None and sender.id_type == "open_id" else None
            items.append(RawMessage(
                message_id=m.message_id, chat_id=m.chat_id, create_time_ms=int(m.create_time),
                sender_open_id=open_id, sender_type=sender.sender_type if sender is not None else "",
                msg_type=m.msg_type, content=m.body.content if m.body is not None else "",
                parent_id=getattr(m, "parent_id", None) or None))
        return Page(items=items, page_token=resp.data.page_token or None, has_more=bool(resp.data.has_more))

    async def download(self, message_id: str, file_key: str) -> bytes:
        req = GetMessageResourceRequest.builder().message_id(message_id).file_key(file_key).type("file").build()
        return await self._call(lambda opt: self.client.im.v1.message_resource.aget(req, opt),
                                lambda r: r.file.read())

    async def upload_file(self, name: str, data: bytes) -> str:
        req = (CreateFileRequest.builder()
               .request_body(CreateFileRequestBody.builder().file_type("stream").file_name(name)
                             .file(io.BytesIO(data)).build())
               .build())
        return await self._call(lambda opt: self.client.im.v1.file.acreate(req, opt),
                                lambda r: r.data.file_key)

    async def upload_image(self, data: bytes) -> str:
        req = (CreateImageRequest.builder()
               .request_body(CreateImageRequestBody.builder().image_type("message")
                             .image(io.BytesIO(data)).build())
               .build())
        return await self._call(lambda opt: self.client.im.v1.image.acreate(req, opt),
                                lambda r: r.data.image_key)
