"""飞书收消息（第 3.1 节"只认你""不漏、不重"）。

只处理用户本人 open_id 的单聊；别的只记一行日志，不记正文和发件人。
实时推来的消息不推进"读到哪了"，只有补收按顺序处理过的才推进（Task 26）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from megent.channels.feishu.api import FeishuApi, RawMessage
from megent.control.intake import InboundMessage, Intake, is_stop, owned_path, place_inside, safe_file_name
from megent.logs import log_event
from megent.paths import Paths

log = logging.getLogger("megent.feishu")

MESSAGE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


@dataclass(frozen=True)
class ParsedMessage:
    message_id: str
    chat_id: str
    chat_type: str
    sender_open_id: str | None
    sender_type: str
    msg_type: str
    text: str
    file_key: str | None
    file_name: str | None
    create_time_ms: int
    parent_id: str | None


def extract_text(msg_type: str, content_json: str) -> tuple[str, str | None, str | None]:
    try:
        content = json.loads(content_json) if content_json else {}
    except (TypeError, ValueError):
        content = {}
    if not isinstance(content, dict):
        content = {}
    if msg_type == "text":
        return str(content.get("text", "")), None, None
    if msg_type == "file":
        return "", content.get("file_key"), content.get("file_name")
    if msg_type == "post":
        # 结构：{"<语言>": {"title": "", "content": [[{"tag": "text", "text": "…"}, …], …]}}；也可能直接是 {"title", "content"}
        body = content if "content" in content else next((v for v in content.values() if isinstance(v, dict)), {})
        lines = []
        for para in body.get("content") or []:
            if isinstance(para, list):
                lines.append("".join(str(seg.get("text", "")) for seg in para if isinstance(seg, dict)))
        return "\n".join(lines), None, None     # 标题不进正文
    return f"[{msg_type}]", None, None


def parse_event(data) -> ParsedMessage:
    """P2ImMessageReceiveV1 → ParsedMessage。create_time 是毫秒，可能是字符串。"""
    ev = data.event
    msg, sender = ev.message, ev.sender
    open_id = sender.sender_id.open_id if sender is not None and sender.sender_id is not None else None
    text, file_key, file_name = extract_text(msg.message_type, msg.content)
    return ParsedMessage(message_id=msg.message_id, chat_id=msg.chat_id, chat_type=msg.chat_type,
                         sender_open_id=open_id, sender_type=sender.sender_type if sender is not None else "",
                         msg_type=msg.message_type, text=text, file_key=file_key, file_name=file_name,
                         create_time_ms=int(msg.create_time), parent_id=msg.parent_id or None)


def parse_raw(m: RawMessage) -> ParsedMessage:
    """补收来的：都是单聊。"""
    text, file_key, file_name = extract_text(m.msg_type, m.content)
    return ParsedMessage(message_id=m.message_id, chat_id=m.chat_id, chat_type="p2p",
                         sender_open_id=m.sender_open_id, sender_type=m.sender_type, msg_type=m.msg_type,
                         text=text, file_key=file_key, file_name=file_name, create_time_ms=m.create_time_ms,
                         parent_id=m.parent_id)


class FeishuInbound:
    def __init__(self, settings, intake: Intake, api: FeishuApi, paths: Paths, binding=None, positions=None):
        self.settings, self.intake, self.api, self.paths, self.binding = settings, intake, api, paths, binding
        self.positions = positions          # ReadPosition（Task 26）；绑定时写第一次的位置（Task 28）
        self._holding = False
        self._held: list[ParsedMessage] = []
        self._gap_epoch = 0                                 # 每次断线加一：放攒下的消息途中又断了，放完也继续攒
        self._inflight: dict[str, asyncio.Lock] = {}     # 同一条消息同一时间只处理一路（实时和补收撞上时）

    # ---- 断线、补收期间先攒着（Task 26） ----

    def hold(self) -> None:
        self._holding = True

    def mark_gap(self) -> None:
        """长连接断了，或者刚启动、还没补收过：从这一刻起到补收跑完，实时消息都先攒着。"""
        self._gap_epoch += 1
        self.hold()

    async def release(self, keep_holding: bool = False) -> None:
        if keep_holding:
            # 什么都不处理，原样留着、继续攒：等下一次补收取到中间漏掉的再按顺序一起放
            self._holding = True
            return
        epoch = self._gap_epoch
        while self._held:
            await self._process(self._held.pop(0))
        if self._gap_epoch == epoch:      # 放的途中又断线了：继续攒，等下一次补收
            self._holding = False

    def is_owner_p2p(self, m: ParsedMessage) -> bool:
        owner = self.settings.get("feishu.owner_open_id")
        return bool(owner) and m.sender_open_id == owner and m.chat_type == "p2p"

    def _inbound(self, m: ParsedMessage, files: list[Path]) -> InboundMessage:
        return InboundMessage("feishu", m.message_id, m.text, m.create_time_ms / 1000, files, m.parent_id,
                              feishu_ms=m.create_time_ms, orig_files=[m.file_name or "file"] if files else [])

    async def on_message(self, m: ParsedMessage, from_backfill: bool = False) -> None:
        # 0. 本人的"停"最先处理：不进绑定分流，也不被补收期间的"先攒着"挡住
        if self.is_owner_p2p(m) and is_stop(m.text):
            await self.intake.handle(self._inbound(m, []))
            return
        # 断线、补收期间：实时推来的先攒着
        if self._holding and not from_backfill:
            self._held.append(m)
            return
        await self._process(m)

    async def _process(self, m: ParsedMessage) -> None:
        # 1. 正在绑定：交给绑定
        if self.binding is not None and self.binding.active():
            await self.binding.offer(m)
            return
        # 2. 只认用户的单聊
        if not self.is_owner_p2p(m):
            log_event(log, "feishu.ignored", reason="group" if m.chat_type != "p2p" else "non_owner")
            return
        # 3. 处理过的不再下载；同一条正在另一路处理（下载中）的，等它做完再查
        lock = self._inflight.setdefault(m.message_id, asyncio.Lock())
        try:
            async with lock:
                if self.intake.is_seen("feishu", m.message_id):
                    return
                await self._download_and_hand_over(m)
        finally:
            if not lock.locked() and self._inflight.get(m.message_id) is lock:
                del self._inflight[m.message_id]

    async def _download_and_hand_over(self, m: ParsedMessage) -> None:
        files: list[Path] = []
        if m.file_key:
            if not MESSAGE_ID_RE.match(m.message_id):
                log_event(log, "feishu.bad_message_id")
            else:
                data = await self.api.download(m.message_id, m.file_key)
                folder = owned_path(self.paths.home, self.paths.home / "incoming" / m.message_id)
                dest = place_inside(folder, safe_file_name(m.file_name or "file"))
                with dest.open("xb") as out:
                    out.write(data)
                files.append(dest)
        # 4. 交给收消息；不在这里推进"读到哪了"
        await self.intake.handle(self._inbound(m, files))
