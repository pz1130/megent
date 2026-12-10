"""消息路由（第 3.2、3.5、5.1、5.5、5.6、8.11 节；附录 F cmd.*）。
不是派活的话（换语言、"复制我"、纠正第 N 条、忘掉、记下了哪些、归工作……）在这里认出来、做掉。
- classify 只看不改；Intake 把这句话、"已收到"和一行 routed_ops 放在同一个事务里存下，再调 run_op。
- run_op 做完才把那一行置 done；中途崩溃，启动后 resume_pending 按 id 顺序补做（Task 30）。
  各操作用 op:<id> 当自己的请求编号，重做一遍不会重复写。run_op 和 resume_pending 共用一把顺序锁。
- "忘掉"卡：作答和 pending_forgets 那一行在同一个事务里；真正的删除在提交之后的 run_pending 里。
- 日志只记编号和种类，不记正文。
"""
from __future__ import annotations
import asyncio
import json
import logging
import re
import shutil
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from megent.aio import spawn
from megent.cards import Card, CardOption, CardService
from megent.db import now_iso, transaction
from megent.drawers import Drawer, TASK_DRAWERS, change_task_drawer
from megent.history.store import HistoryStore
from megent.i18n import command_matches, drawer_from_word, lang_by_name, set_default_lang, t
from megent.logs import log_event
from megent.memory.store import MemoryStore, RecordStatus
from megent.models.gateway import ModelFatal, ModelUnavailable
from megent.outbox import Notifier, OutgoingKind
from megent.tasks.store import TaskStore
log = logging.getLogger("megent.router")
FORGET_CARD = "forget"
REVIEW_SESSION_OWNER = "rv_main"
_CHAPTER = re.compile(r"^\s*第\s*(\d+)\s*章\s*第\s*(\d+)\s*条")
# 按 classify 表的顺序：(命令词, kind, 用不用"第 3 章第 2 条"换过的文字)
_SIMPLE = (("copy_me", "copy_me"), ("profile", "profile"), ("overview", "overview"))
_NUMBERED = (("wrong", "wrong"), ("item_drawer", "item_drawer"), ("forget", "forget"))
_LATER = (("noted_which", "noted_which"), ("undo", "undo"), ("task_drawer", "task_drawer"))
@dataclass(frozen=True)
class Routed:
    kind: str           # language / copyme / review_file / copy_me / profile / overview / done_reading / wrong /
                        # item_drawer / forget / noted_which / undo / task_drawer / exam_tell
    groups: dict
class CommandSet(Protocol):
    kinds: frozenset[str]
    def classify(self, text: str) -> Routed | None: ...
    async def handle(self, routed: Routed, text: str, files: list[Path], channel: str,
                     entry_id: int, reply_to: str | None, page_task: str | None, op_id: str) -> None: ...

def _groups(m: re.Match) -> dict:
    return {k: (v if v is not None else "") for k, v in m.groupdict().items()}
class MessageRouter:
    def __init__(self, conn: sqlite3.Connection, *, settings, notifier: Notifier, cards: CardService,
                 history: HistoryStore, tasks: TaskStore, copyme, review, noted, forgetter, summaries, profile,
                 exam=None, memory: MemoryStore | None = None, push: Callable[[str, dict], Awaitable[None]]) -> None:
        self._conn = conn
        self._settings = settings
        self._notifier = notifier
        self._cards = cards
        self._history = history
        self._tasks = tasks
        self._commands: list[CommandSet] = []
        self._copyme = copyme
        self._review = review
        self._noted = noted
        self._forgetter = forgetter
        self._summaries = summaries
        self._profile = profile
        self._exam = exam
        self._memory = memory
        self._push = push
        self.evidence = None
        self.weekly_forget = None
        self.skill_guard = None
        self.on_retry: Callable[[], None] | None = None
        self._forget_lock = asyncio.Lock()
        self._lock = asyncio.Lock()           # 顺序锁：run_op 和 resume_pending 共用
        self._background: set[asyncio.Task] = set()
        # 回改认不出时把这句话当新任务：Intake 构造时填进来 (text, files, channel, op_id) -> task_id
        self.fallback: Callable[[str, list[Path], str, str], Awaitable[str | None]] | None = None
        self._route_plain = None
        cards.on_answer(FORGET_CARD, self._on_forget_answer, self._after_forget_answer)
    def add_commands(self, cs: CommandSet) -> None:
        self._commands.append(cs)
        if self._route_plain is not None and hasattr(cs, "route_plain"):
            cs.route_plain = self._route_plain

    def bind_plain_route(self, route) -> None:
        self._route_plain = route
        for commands in self._commands:
            if hasattr(commands, "route_plain"):
                commands.route_plain = route

    # ---- 认 ----
    def classify(self, text: str, files: list[Path], reply_to: str | None, *,
                 channel: str | None = None, to_copyme: str | None = None) -> Routed | None:
        text = text or ""
        if to_copyme is not None:
            return Routed("copyme", {"persona_id": to_copyme})
        m = command_matches("switch_language", text)
        if m is not None and lang_by_name(m.group("lang")) is not None:
            return Routed("language", _groups(m))
        if self._copyme.active() and channel != "client":
            return Routed("copyme", {})
        for commands in self._commands:
            explicit = getattr(commands, "classify_explicit", commands.classify)
            if (routed := explicit(text)) is not None:
                return routed
        if any(Path(f).suffix.lower() == ".docx" for f in files) and \
                self._conn.execute("SELECT 1 FROM drafts LIMIT 1").fetchone() is not None:
            return Routed("review_file", {})
        for key, kind in _SIMPLE:
            if (m := command_matches(key, text)) is not None:
                return Routed(kind, _groups(m))
        if (m := command_matches("done_reading", text)) is not None and (
                self._review.has_open_draft() or self._conn.execute(
                    "SELECT 1 FROM drafts WHERE status='closing'").fetchone()):
            return Routed("done_reading", _groups(m))
        norm = _CHAPTER.sub(r"第\1.\2条", text)
        for key, kind in _NUMBERED:
            if (m := command_matches(key, norm)) is not None:
                return Routed(kind, _groups(m))
        for key, kind in _LATER:
            if (m := command_matches(key, text)) is not None:
                return Routed(kind, _groups(m))
        for commands in self._commands:
            cue = getattr(commands, "classify_cue", None)
            if cue is not None and (routed := cue(text)) is not None:
                return routed
        if self._exam is not None and self._exam.pending_tell():
            return Routed("exam_tell", {})
        return None
    def session_for(self, routed: Routed) -> str:
        """这句话记进哪个会话：进行中的"复制我"，或者长期的 review 会话。调用方可在事务里调。"""
        if routed.kind == "copyme":
            sid = self._copyme.session_id()
            if sid is not None:
                return sid
        r = self._conn.execute("SELECT id FROM sessions WHERE kind='review' ORDER BY created_at, rowid "
                               "LIMIT 1").fetchone()
        return r[0] if r is not None else self._history.new_session(REVIEW_SESSION_OWNER, kind="review")
    # ---- 做 ----
    def _resolve(self, n: str) -> str | None:
        n = (n or "").strip()
        if "." in n:
            return self._review.resolve(n)
        try:
            return self._summaries.resolve(int(n))
        except ValueError:
            return None
    async def _say(self, key: str, params: dict, task_id: str | None = None) -> None:
        await self._notifier.say(task_id, OutgoingKind.TEXT, {"text_key": key, "params": params})
    async def _not_found(self, n: str) -> None:
        await self._say("memory.no_such_item", {"n": n})
    async def handle(self, routed: Routed, text: str, files: list[Path], channel: str, entry_id: int,
                     reply_to: str | None, op_id: str = "", page_task: str | None = None) -> None:
        if self._settings.get("system.quarantine"):
            return
        g = routed.groups
        kind = routed.kind
        files = [Path(f) for f in files]
        log_event(log, "router.handle", kind=kind, entry_id=entry_id, op_id=op_id or None, files=len(files))
        for commands in self._commands:
            if kind in commands.kinds:
                await commands.handle(routed, text, files, channel, entry_id, reply_to, page_task, op_id)
                return
        if kind == "language":
            await self._switch_language(g.get("lang", ""))
        elif kind == "copyme":
            await self._copyme.on_message(text, files, channel, entry_id, op_id=op_id or None)
        elif kind == "review_file":
            doc = next(f for f in files if f.suffix.lower() == ".docx")
            if await self._review.apply_file(doc) is None:
                if self.fallback is None:
                    raise RuntimeError("router has no fallback for a plain file")
                await self.fallback(text, files, channel, op_id)
        elif kind == "copy_me":
            await self._copyme.start(channel)
        elif kind == "profile":
            await self._profile.export(op_ref=op_id or None)
        elif kind == "overview":
            await self._profile.overview(text, op_ref=op_id or None)
        elif kind == "done_reading":
            await self._review.close()
        elif kind == "wrong":
            n = g.get("n", "")
            match = command_matches("wrong", _CHAPTER.sub(r"第\1.\2条", text))
            rest = match.group("rest") if match is not None else ""
            rid = self._resolve(n)
            if rid is None:
                await self._not_found(n)
            else:
                await self._review.correct(n, rest, entry_id, text, op_id or f"e:{entry_id}")
                if self.evidence is not None:
                    try:
                        row = self._conn.execute("SELECT drawer FROM memory_records WHERE id=?", (rid,)).fetchone()
                        drawer = row[0] if row else "work"
                        ev_drawer = drawer if drawer in ("work", "personal") else "work"
                        self.evidence.add(ev_drawer, "correction", f"entry:{entry_id}", {"record_id": rid, "said": text})
                    except Exception as exc:
                        log_event(log, "evidence.hook_failed", hook="correction", error_type=type(exc).__name__)
        elif kind == "item_drawer":
            n = g.get("n", "")
            drawer = drawer_from_word(g.get("drawer", ""))
            if drawer is None or self._resolve(n) is None or not await self._review.move(n, drawer, channel):
                await self._not_found(n)
        elif kind == "forget":
            await self._send_forget_card(g.get("n", ""), op_id)
        elif kind == "noted_which":
            await self._noted.list_latest(None)
        elif kind == "undo":
            n = g.get("n", "")
            if not await self._noted.undo(int(n)):
                await self._not_found(n)
        elif kind == "task_drawer":
            await self._move_task(g.get("drawer", ""), reply_to, channel)
        elif kind == "exam_tell":
            await self._exam.on_tell(text, entry_id)
        else:
            raise ValueError(f"unknown routed kind {kind!r}")
    async def _switch_language(self, name: str) -> None:
        lang = lang_by_name(name)
        if lang is None:                  # classify 已经核对过；走到这里说明直接调用给错了
            raise ValueError("unknown language name")
        self._settings.set("ui.language", lang)
        set_default_lang(lang)
        try:
            await self._push("settings.changed", {})
        except Exception as e:          # 推送失败不挡回话：客户端下次打开会重新读
            log_event(log, "router.push_failed", error_type=type(e).__name__)
        await self._say("lang.switched", {"name": t("lang.name", lang=lang)})
        log_event(log, "router.language", lang=lang)
    async def _send_forget_card(self, n: str, op_id: str) -> None:
        rid = self._current_record(self._resolve(n))
        if rid is None:
            await self._not_found(n)
            return
        card_id = None
        if op_id.startswith("op:"):
            card_id = "c_" + op_id.replace(":", "")          # 同一句话重做：同一张卡，不再发第二张
            if self._conn.execute("SELECT 1 FROM cards WHERE id=?", (card_id,)).fetchone() is not None:
                return
        await self._cards.create(None, FORGET_CARD, {"text_key": "memory.forget_prompt", "params": {"n": n}},
                                 [CardOption("record_only", label_key="memory.forget_record_only"),
                                  CardOption("with_source", label_key="memory.forget_with_source")],
                                 data={"record_id": rid, "n": n}, card_id=card_id)

    def _current_record(self, rid: str | None) -> str | None:
        if rid is not None and self._memory is not None:
            try:
                rec = self._memory.current_of(rid)
                rid = rec.id if rec.status not in (RecordStatus.DELETED, RecordStatus.SUPERSEDED) else None
            except KeyError:
                rid = None
        return rid
    async def _move_task(self, word: str, reply_to: str | None, via: str) -> None:
        drawer = drawer_from_word(word)
        tid = None
        if reply_to:
            r = self._conn.execute("SELECT task_id FROM outbox WHERE external_id=? AND task_id IS NOT NULL "
                                   "ORDER BY id DESC LIMIT 1", (reply_to,)).fetchone()
            tid = r[0] if r is not None else None
        if tid is None:
            r = self._conn.execute("SELECT id FROM tasks ORDER BY created_at DESC, rowid DESC LIMIT 1").fetchone()
            tid = r[0] if r is not None else None
        if tid is None or drawer not in {str(d) for d in TASK_DRAWERS}:
            await self._not_found("-")
            return
        change_task_drawer(self._conn, tid, Drawer.parse(drawer), via)
        await self._say("drawer.moved", {"drawer": t(f"drawer.{drawer}"), "title": self._tasks.get(tid).title},
                        task_id=tid)
    # ---- "忘掉"卡 ----
    def _on_forget_answer(self, card: Card, option_id: str) -> list[int]:
        """和卡片改成 answered 在同一个事务里：只写一行 pending_forgets。"""
        rid = self._current_record(card.data["record_id"])
        if rid is None:
            return []
        self._forgetter.request(rid, with_source=option_id == "with_source",
                                via=card.answered_via or "client", n=card.data.get("n"))
        return []
    def _after_forget_answer(self, card: Card, option_id: str) -> None:
        task = spawn(self.resume_forgetting(), what="forget")
        self._background.add(task)
        def done(tk: asyncio.Task) -> None:
            self._background.discard(tk)
            if not tk.cancelled() and tk.exception() is not None:
                log_event(log, "router.forget_failed", error_type=type(tk.exception()).__name__)
                if self.on_retry is not None:
                    self.on_retry()
        task.add_done_callback(done)

    async def resume_forgetting(self) -> int:
        if self._settings.get("system.quarantine"):
            return 0
        async with self._forget_lock:
            n = await self._forgetter.run_pending(self._notifier, strict=True)
            if self.weekly_forget is not None:
                voided = self.weekly_forget.voided_cards()
                if voided:
                    await self._cards.announce_void(voided)
            if self.skill_guard is not None:
                for oid in self.skill_guard.announcements():
                    await self._notifier.announce(oid)
            return n
    # ---- 存下的操作 ----
    async def run_op(self, op_id: int) -> None:
        async with self._lock:
            # 新操作排在先前已接收的操作后面。
            ids = [r[0] for r in self._conn.execute(
                "SELECT id FROM routed_ops WHERE status='pending' AND id<=? ORDER BY id", (op_id,))]
            for i in ids:
                try:
                    await self._run(i)
                except (ModelFatal, ModelUnavailable, OSError):
                    await self._pending_controls(op_id)
                    if self.on_retry is not None:
                        self.on_retry()
                    return
    async def _pending_controls(self, through_id):
        # A background operation waiting for resume must let control and status commands run.
        rows = self._conn.execute(
            "SELECT id FROM routed_ops WHERE status='pending' AND kind IN ('pause','continue','stop_one','what_doing') "
            "AND id<=? ORDER BY id", (through_id,)).fetchall()
        for (op_id,) in rows:
            await self._run(op_id)

    async def resume_pending(self) -> int:
        if self._settings.get("system.quarantine"):
            return 0
        async with self._lock:
            ids = [r[0] for r in self._conn.execute(
                "SELECT id FROM routed_ops WHERE status='pending' ORDER BY id")]
            for i in ids:
                try:
                    await self._run(i)
                except (ModelFatal, ModelUnavailable, OSError):
                    await self._pending_controls(ids[-1])
                    raise
        if ids:
            log_event(log, "router.resumed", count=len(ids))
        return len(ids)
    async def _run(self, op_id: int) -> None:
        if self._settings.get("system.quarantine"):
            return
        row = self._conn.execute(
            "SELECT kind, groups, entry_id, files, reply_to, channel, status, page_task FROM routed_ops WHERE id=?",
            (op_id,)).fetchone()
        if row is None or row[6] != "pending":
            return
        kind, groups, entry_id, files_json, reply_to, channel, _, page_task = row
        files = [Path(p) for p in json.loads(files_json)]
        try:
            entry = self._history.get(entry_id)
            if not entry.deleted:
                text = entry.content.get("text", "")
                await self.handle(Routed(kind, json.loads(groups)), text, files, channel, entry_id, reply_to,
                                  op_id=f"op:{op_id}", **({"page_task": page_task} if page_task else {}))
        except (ModelFatal, ModelUnavailable, OSError) as e:
            log_event(log, "router.op_retry", op_id=op_id, kind=kind, error_type=type(e).__name__)
            raise
        except Exception as e:
            from megent.models.gateway import format_error_detail
            detail = format_error_detail(e)
            log_event(log, "router.op_failed", op_id=op_id, kind=kind, error_type=type(e).__name__, detail=detail)
            reason = f"{t('task.reason.internal_error')}\n{detail}" if detail else t("task.reason.internal_error")
            with transaction(self._conn):
                self._conn.execute("UPDATE routed_ops SET status='failed', done_at=? WHERE id=? AND status='pending'",
                                   (now_iso(), op_id))
                oid = self._notifier.enqueue(None, OutgoingKind.TEXT, {
                    "text_key": "task.failed", "params": {"reason": reason}})
            self._remove_files(op_id, files)
            await self._notifier.announce(oid)
            return
        with transaction(self._conn):
            self._conn.execute("UPDATE routed_ops SET status='done', done_at=? WHERE id=? AND status='pending'",
                               (now_iso(), op_id))
        self._remove_files(op_id, files)
    @staticmethod
    def _remove_files(op_id: int, files: list[Path]) -> None:
        for d in {f.parent for f in files if f.parent.name == str(op_id)}:
            try:
                shutil.rmtree(d)
            except OSError as e:      # 删不掉留给启动时的清理
                log_event(log, "router.cleanup_failed", op_id=op_id, error_type=type(e).__name__)
