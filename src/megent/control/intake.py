"""收消息与去重（第 3.1 节）。

阶段 0 的临时做法：每条不是"停"的消息开一个新任务；阶段 2 换成"你的一句话归哪个任务"的五步。
原则：附件先放进工作目录，再建任务。任务一出现在数据库里，附件就已经在它的工作目录里了。
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import json
import sqlite3
import time
import unicodedata
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from megent.chat_items import user_item
from megent.control.conversations import copied_to_task, with_conversation
from megent.db import now_iso, transaction
from megent.drawers import resolve_task_drawer
from megent.harness.turns import current_controls, current_mode, task_groups
from megent.history.store import EntryKind, HistoryStore
from megent.logs import log_event
from megent.paths import Paths
from megent.personas import DEFAULT_PERSONA
from megent.settings import Settings
from megent.tasks.store import TaskState, TaskStore, new_task_id
from megent.control.stop_record import latest_feishu_stop_ms, record_stop

if TYPE_CHECKING:
    from megent.control.router import MessageRouter, Routed
log = logging.getLogger("megent.intake")

STOP_WORDS = frozenset({"停", "停止", "stop"})
TITLE_CHARS = 40
FILE_NAME_MAX_BYTES = 200
EXT_MAX_CHARS = 20


def is_stop(text: str) -> bool:
    return text.strip().lower() in STOP_WORDS


@dataclass
class InboundMessage:
    channel: str
    external_id: str
    text: str
    sent_at: float                       # 只用来算"回复晚了多久"
    files: list[Path] = field(default_factory=list)
    reply_to: str | None = None
    feishu_ms: int | None = None
    page_task: str | None = None
    force_new: bool = False
    orig_files: list[str] | None = None
    persona_id: str | None = None
    to_copyme: str | None = None


@dataclass(frozen=True)
class HandleResult:
    duplicate: bool
    task_id: str | None
    stopped: bool


def safe_file_name(name: str) -> str:
    """附件原名只用来起一个安全的文件名：不含 /，不是 . 或 ..，UTF-8 不超过 200 字节。"""
    name = unicodedata.normalize("NFC", name)
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in name if not unicodedata.category(c).startswith("C"))
    name = name.strip()
    if name in ("", ".", ".."):
        return "file"
    if len(name.encode("utf-8")) > FILE_NAME_MAX_BYTES:
        stem, dot, ext = name.rpartition(".")
        if dot and stem and len(ext) <= EXT_MAX_CHARS:
            base, suffix = stem, "." + ext
        else:
            base, suffix = name, ""
        budget = FILE_NAME_MAX_BYTES - len(suffix.encode("utf-8"))
        base = base.encode("utf-8")[:budget].decode("utf-8", errors="ignore")
        name = base + suffix
        if name in ("", ".", ".."):
            return "file"
    return name


def owned_path(home: Path, path: Path) -> Path:
    """Reject parent traversal and symlink components beneath the service-owned home."""
    rel = path.relative_to(home)
    if ".." in rel.parts:
        raise ValueError("invalid attachment path")
    current = home
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("symlink in attachment path")
    return path


def place_inside(directory: Path, name: str) -> Path:
    """在 directory 里给 name 找一个还没有文件的位置；同名的依次试 <stem>-2<suffix>、-3……"""
    directory.mkdir(parents=True, exist_ok=True)
    candidate = directory / name
    stem, suffix = Path(name).stem, Path(name).suffix
    n = 2
    while candidate.exists() or candidate.is_symlink():
        candidate = directory / f"{stem}-{n}{suffix}"
        n += 1
    if candidate.resolve().parent != directory.resolve():
        raise ValueError(f"file name escapes directory: {name!r}")
    return candidate


def _unlink_all(files: list[Path]) -> None:
    """删原件。只在提交之后调：删不掉就记一行，不抛出（剩下的由 sweep_orphans 清）。"""
    for f in files:
        try:
            f.unlink(missing_ok=True)
        except OSError as e:
            log_event(log, "intake.unlink_failed", error_type=type(e).__name__)


def _remove_tree(d: Path) -> bool:
    try:
        shutil.rmtree(d)
        return True
    except OSError as e:   # 一个删不掉的目录不能让启动失败
        log_event(log, "intake.sweep_failed", dir=d.name, error_type=type(e).__name__)
        return False


class Intake:
    def __init__(self, conn: sqlite3.Connection, paths: Paths, tasks: TaskStore, history: HistoryStore,
                 stop_all: Callable[[str, int], Awaitable[Any]], wake: Callable[[], None],
                 push: Callable[[str, dict], Awaitable[None]] | None = None,
                 router: MessageRouter | None = None, task_router=None, inbox=None):
        self._conn = conn
        self._paths = paths
        self._tasks = tasks
        self._history = history
        self._stop_all = stop_all
        self._wake = wake
        self._push = push
        self._router = router
        self._deciding: dict[tuple[str, str], asyncio.Event] = {}
        self._task_router = task_router
        if task_router is not None:
            from megent.control.routing import RoutingDelivery
            self._delivery = RoutingDelivery(self, task_router, inbox)
        if router is not None:
            router.fallback = self._fallback_task     # 发回来的 Word 认不出是档案：当成普通的活
            if bind_plain_route := getattr(router, "bind_plain_route", None):
                bind_plain_route(self.route_plain)
    @property
    def paths(self) -> Paths:
        return self._paths

    @property
    def _routed_root(self) -> Path:
        return self._paths.home / "routed"

    def is_seen(self, channel: str, external_id: str) -> bool:
        return self._conn.execute("SELECT 1 FROM inbound_seen WHERE channel=? AND external_id=?",
                                  (channel, external_id)).fetchone() is not None

    def _mark_seen(self, msg: InboundMessage) -> bool:
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO inbound_seen (channel, external_id, received_at) VALUES (?,?,?)",
            (msg.channel, msg.external_id, now_iso()))
        return cur.rowcount > 0

    async def handle(self, msg: InboundMessage) -> HandleResult:
        if self._task_router is not None:
            self._delivery.validate_uploads(msg)
        # 1. "停"：去重记录和"这些任务已取消"一起提交，之后再做清理
        if is_stop(msg.text):
            with transaction(self._conn):
                inserted = self._mark_seen(msg)
                rid = record_stop(self._tasks, msg.channel, feishu_ms=msg.feishu_ms) if inserted else None
            _unlink_all(msg.files)
            if rid is None:
                log_event(log, "intake.duplicate", channel=msg.channel)
                return HandleResult(True, None, False)
            log_event(log, "intake.stop", channel=msg.channel, request_id=rid)
            await self._stop_all(msg.channel, rid)
            return HandleResult(False, None, True)

        # 2. 预检（只是省事，真正的去重在第 4 步）
        if self.is_seen(msg.channel, msg.external_id):
            _unlink_all(msg.files)
            log_event(log, "intake.duplicate", channel=msg.channel)
            return HandleResult(True, None, False)

        # 2b. 不是派活的话（"复制我"、纠正、忘掉、换语言……）交给路由
        if self._router is not None and not Settings(self._conn).get("system.quarantine"):
            redacted_text = self._history.redactor.redact(msg.text).text
            try:
                routed = self._router.classify(redacted_text, msg.files, msg.reply_to,
                                               channel=msg.channel, to_copyme=msg.to_copyme)
            except TypeError:
                routed = self._router.classify(redacted_text, msg.files, msg.reply_to)
            # "＋ 新对话"的第一句也认定时任务：确认后它自成一个对话；认不出时 route_plain 照旧按新事开（带着 force_new）
            if routed is not None:
                return await self._handle_routed(msg, routed)
        if self._task_router is not None and not Settings(self._conn).get("system.quarantine"):
            key = (msg.channel, msg.external_id)
            while key in self._deciding:
                await self._deciding[key].wait()
                if self.is_seen(*key):
                    _unlink_all(msg.files)
                    return HandleResult(True, None, False)
            finished = self._deciding[key] = asyncio.Event()
            try:
                decision = await self._task_router.decide(msg.text, msg.channel, msg.reply_to, msg.page_task,
                                                          msg.force_new, external_id=msg.external_id,
                                                          allow_habit_edit=not msg.files and bool(msg.text.strip()))
                return await self._delivery.handle(msg, decision)
            finally:
                del self._deciding[key]
                finished.set()
        # 3. 附件先放进工作目录；这时还没有任务，谁都看不到这个目录
        tid = new_task_id()
        names = self._place_files(tid, msg.files)
        # 4. 去重记录、任务、对话历史一起提交
        duplicate, entry_id = False, None
        with transaction(self._conn):
            if not self._mark_seen(msg):
                duplicate = True
            else:
                entry_id = self._create_task_in_txn(tid, msg.text, msg.channel, msg.sent_at, names,
                                                    msg.feishu_ms, (msg.channel, msg.external_id),
                                                    persona_id=msg.persona_id or DEFAULT_PERSONA)
        # 5. 提交之后
        if duplicate:
            shutil.rmtree(self._paths.tasks_root / tid, ignore_errors=True)
            _unlink_all(msg.files)
            log_event(log, "intake.duplicate", channel=msg.channel)
            return HandleResult(True, None, False)
        _unlink_all(msg.files)
        await self._after_task_created(tid, entry_id, msg.channel, len(names))
        return HandleResult(False, tid, False)
    def _place_files(self, tid: str, files: list[Path]) -> list[str]:
        names: list[str] = []
        if files:
            work = self._paths.task_dirs(tid).work
            for f in files:
                dest = place_inside(work, safe_file_name(f.name))
                try:
                    os.link(f, dest)
                except OSError:
                    shutil.copy2(f, dest)
                names.append(dest.name)
        return names
    def _create_task_in_txn(self, tid: str, text: str, channel: str, sent_at: float, names: list[str],
                            feishu_ms: int | None, seen: tuple[str, str] | None, *,
                            persona_id: str = DEFAULT_PERSONA) -> int:
        """调用方开事务：建任务和它的第一条对话记录，登记到 inbound_seen 那一行，返回对话记录编号。"""
        sid = self._history.new_session(tid)
        title = self._history.redactor.redact(text).text[:TITLE_CHARS].replace("\n", " ")
        settings = Settings(self._conn)
        choice = resolve_task_drawer(text, work_words=settings.get("drawers.work_words"))
        prompt_version = settings.get("prompts.task_version")
        mode = current_mode(settings)
        self._tasks.create(sid, title, channel, inbound_sent_at=sent_at, task_id=tid,
                           drawer=choice.drawer, drawer_basis=choice.basis,
                           open_groups=task_groups(settings, prompt_version, choice.drawer, mode=mode),
                           prompt_version=prompt_version,
                           caps=settings.get("limits.task_default"),
                           persona_id=persona_id, mode=mode, **current_controls(settings))
        entry_id = self._history.append(sid, EntryKind.USER_MESSAGE, {"text": text, "files": names},
                                        role="user", channel=channel)
        if seen is not None:
            self._conn.execute("UPDATE inbound_seen SET task_id=? WHERE channel=? AND external_id=?",
                               (tid, seen[0], seen[1]))
        if feishu_ms is not None:
            last = latest_feishu_stop_ms(self._conn)
            if last is not None and feishu_ms < last:
                self._tasks.transition(tid, TaskState.CANCELLED, "sent before stop")
        return entry_id
    async def _after_task_created(self, tid: str, entry_id: int, channel: str, files: int) -> None:
        log_event(log, "intake.task_created", channel=channel, task_id=tid, files=files)
        if self._push is not None:
            try:
                item = with_conversation(self._conn, user_item(self._history.get(entry_id), tid))
                await self._push("chat.appended", {"item": item})
            except Exception as e:   # 推送失败不能挡住调度：任务已经提交了
                log_event(log, "intake.push_failed", task_id=tid, error_type=type(e).__name__)
        self._wake()
    # ---- 路由的话 ----
    async def _handle_routed(self, msg: InboundMessage, routed: Routed) -> HandleResult:
        router = self._router
        root = self._routed_root
        tmp = final = None
        names: list[str] = []
        # 附件先拷进 routed/<临时编号>/，和建任务前先放附件一个道理
        if msg.files:
            tmp = root / ("tmp-" + uuid.uuid4().hex[:12])
            for f in msg.files:
                dest = place_inside(tmp, safe_file_name(f.name))
                try:
                    os.link(f, dest)
                except OSError:
                    shutil.copy2(f, dest)
                names.append(dest.name)
        duplicate, op_id, entry_id = False, None, None
        try:
            with transaction(self._conn):
                if not self._mark_seen(msg):
                    duplicate = True
                else:
                    sid = router.session_for(routed)
                    entry_id = self._history.append(sid, EntryKind.USER_MESSAGE,
                                                    {"text": msg.text, "files": names},
                                                    role="user", channel=msg.channel)
                    groups = {key: value for key, value in routed.groups.items() if key != "rest"}
                    if msg.persona_id is not None and routed.kind == "schedule_maybe":
                        groups["_persona_id"] = msg.persona_id
                    op_id = self._conn.execute(
                        "INSERT INTO routed_ops (channel, external_id, kind, groups, session_id, entry_id, files, "
                        "reply_to, status, created_at, sent_at, feishu_ms, page_task, force_new) VALUES (?,?,?,?,?,?,'[]',?,'pending',?,?,?,?,?)",
                        (msg.channel, msg.external_id, routed.kind, json.dumps(groups, ensure_ascii=False),
                         sid, entry_id, msg.reply_to, now_iso(), msg.sent_at, msg.feishu_ms, msg.page_task, msg.force_new)).lastrowid
                    if tmp is not None:
                        final = root / str(op_id)
                        if final.exists():          # 上次没提交成功留下的同号目录
                            shutil.rmtree(final)
                        os.rename(tmp, final)
                        self._conn.execute("UPDATE routed_ops SET files=? WHERE id=?",
                                           (json.dumps([str(final / n) for n in names], ensure_ascii=False),
                                            op_id))
        except BaseException:
            for d in (tmp, final):
                if d is not None:
                    shutil.rmtree(d, ignore_errors=True)
            raise
        if duplicate:
            if tmp is not None:
                shutil.rmtree(tmp, ignore_errors=True)
            _unlink_all(msg.files)
            log_event(log, "intake.duplicate", channel=msg.channel)
            return HandleResult(True, None, False)
        _unlink_all(msg.files)
        log_event(log, "intake.routed", channel=msg.channel, kind=routed.kind, op_id=op_id, files=len(names))
        async def push_said() -> None:
            if self._push is None:
                return
            try:
                owner = None
                if routed.kind == "copyme":
                    r_own = self._conn.execute("SELECT task_id FROM sessions WHERE id=?", (sid,)).fetchone()
                    owner = r_own[0] if r_own else None
                item = with_conversation(self._conn, user_item(self._history.get(entry_id), owner))
                await self._push("chat.appended", {"item": item})
            except Exception as e:
                log_event(log, "intake.push_failed", op_id=op_id, error_type=type(e).__name__)
        # 带时间的话可能只是一件普通的事：那件事会自己记下、推送这句话，这里等看完再推，免得主聊天出现两遍
        if routed.kind != "schedule_maybe":
            await push_said()
        await router.run_op(op_id)
        if routed.kind == "schedule_maybe" and not copied_to_task(self._conn, entry_id):
            await push_said()
        if routed.kind == "schedule_maybe":
            tid, = self._conn.execute("SELECT task_id FROM inbound_seen WHERE channel=? AND external_id=?",
                                      (msg.channel, msg.external_id)).fetchone()
            return HandleResult(False, tid, False)
        return HandleResult(False, None, False)

    async def route_plain(self, text: str, files: list[Path], channel: str, op_id: str) -> str | None:
        if self._task_router is None or not op_id.startswith("op:"):
            return await self._fallback_task(text, files, channel, op_id)
        number = int(op_id[3:])
        row = self._conn.execute(
            "SELECT channel,external_id,sent_at,reply_to,feishu_ms,page_task,force_new,groups FROM routed_ops WHERE id=?",
            (number,)).fetchone()
        if row is None:
            return None
        via, external, sent, reply, feishu_ms, page, force_new, groups_json = row
        persona_id = json.loads(groups_json).get("_persona_id") if groups_json else None
        msg = InboundMessage(via, external, text, sent if sent is not None else time.time(), list(files),
                             reply_to=reply, feishu_ms=feishu_ms, page_task=page, force_new=bool(force_new),
                             persona_id=persona_id)
        decision = await self._task_router.decide(text, via, reply, page, msg.force_new,
                                                  external_id=external,
                                                  allow_habit_edit=not files and bool(text.strip()))
        result = await self._delivery.handle(msg, decision, routed_op_id=number)
        return result.task_id

    async def _fallback_task(self, text: str, files: list[Path], channel: str, op_id: str) -> str | None:
        """路由认不出的附件：照阶段 0 建一个任务。同一个路由操作重做时不建第二个。"""
        seen: tuple[str, str] | None = None
        sent_at = time.time()
        feishu_ms = None
        if op_id.startswith("op:"):
            r = self._conn.execute("SELECT channel, external_id, sent_at, feishu_ms FROM routed_ops WHERE id=?",
                                   (int(op_id[3:]),)).fetchone()
            if r is not None:
                seen = (r[0], r[1])
                sent_at = r[2] if r[2] is not None else sent_at
                feishu_ms = r[3]
                done = self._conn.execute("SELECT task_id FROM inbound_seen WHERE channel=? AND external_id=?",
                                          seen).fetchone()
                if done is not None and done[0] is not None:
                    return done[0]
        tid = new_task_id()
        names = self._place_files(tid, [Path(f) for f in files])
        with transaction(self._conn):
            entry_id = self._create_task_in_txn(tid, text, channel, sent_at, names, feishu_ms, seen)
            # 旧版路由没有保留飞书时间；已有停止记录时无法证明这条是在停止后发的。
            if seen is not None and seen[0] == "feishu" and feishu_ms is None and latest_feishu_stop_ms(self._conn):
                self._tasks.transition(tid, TaskState.CANCELLED, "unknown send time after stop")
        await self._after_task_created(tid, entry_id, channel, len(names))
        return tid
    def sweep_orphans(self) -> int:
        """启动时、起渠道和调度循环之前调一次，清掉崩溃留下的东西，返回清了几个。"""
        removed = 0
        if self._task_router is not None:
            self._delivery.recover_cleanup()
        root = self._paths.tasks_root
        if not root.is_symlink() and root.is_dir():
            for d in root.iterdir():
                if not d.is_dir():
                    continue
                if self._conn.execute("SELECT 1 FROM tasks WHERE id=?", (d.name,)).fetchone():
                    continue
                cwd = d / "agent_cwd"
                if cwd.is_dir() and any(cwd.iterdir()):
                    log_event(log, "intake.orphan_kept", task_dir=d.name)
                    continue
                removed += _remove_tree(d)
        incoming = self._paths.home / "incoming"
        if not incoming.is_symlink() and incoming.is_dir():
            for d in incoming.iterdir():
                if not d.is_dir():
                    continue
                r = self._conn.execute(
                    "SELECT task_id FROM inbound_seen WHERE channel='feishu' AND external_id=?",
                    (d.name,)).fetchone()
                routed_done = r is not None and r[0] is None and self._conn.execute(
                    "SELECT 1 FROM routed_ops WHERE channel='feishu' AND external_id=?", (d.name,)).fetchone()
                if r is not None and (r[0] is not None or routed_done):
                    removed += _remove_tree(d)
        client_copies = self._paths.home / "incoming-client"
        if not client_copies.is_symlink() and client_copies.is_dir():
            # chat.send 复制完、交给 Intake 之前崩溃留下的副本：原件还在用户那里，客户端重发时会再复制
            for d in client_copies.iterdir():
                if d.is_dir():
                    removed += _remove_tree(d)
        routed = self._routed_root
        if not routed.is_symlink() and routed.is_dir():
            for d in routed.iterdir():
                if not d.is_dir():
                    continue
                if d.name.startswith(("source-", "hold-")) and self._conn.execute(
                        "SELECT 1 FROM route_inputs i JOIN route_log l ON l.id=i.route_id, "
                        "json_each(i.data, CASE WHEN ? THEN '$.archive' ELSE '$.held_files' END) f "
                        "WHERE substr(f.value,1,?)=? AND l.route!='moved' AND "
                        "(l.id=(SELECT MAX(n.id) FROM route_log n WHERE n.channel=l.channel) OR "
                        "EXISTS (SELECT 1 FROM cards WHERE id=json_extract(i.data,'$.picker') AND status='open'))",
                        (d.name.startswith("source-"), len(str(d))+1, str(d)+"/")).fetchone():
                    continue
                if d.name.startswith("hold-") and self._conn.execute(
                        "SELECT 1 FROM cards, json_each(cards.data, '$.held.files') f WHERE kind='route_which' "
                        "AND status='open' AND substr(f.value,1,?)=?", (len(str(d))+1, str(d)+"/")).fetchone():
                    continue
                if d.name.isdigit() and self._conn.execute(
                        "SELECT 1 FROM routed_ops WHERE id=? AND status='pending'", (int(d.name),)).fetchone():
                    continue
                removed += _remove_tree(d)
        if removed:
            log_event(log, "intake.orphans_swept", count=removed)
        return removed
