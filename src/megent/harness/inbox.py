"""没读到的话不丢：插话收件箱（第 7.9 节"插话与改目标"）。

你对一个正在做的任务说的话先存进收件箱；agent 下一轮推理之前取走，取走的那一刻才记进对话历史
（"记进历史"和"置已读"一个事务：重启前要么两件都做了、要么都没做，所以只送一次）。
任务结束时还没读的：做完 / 没做完的开一个接着做的新任务；被你停掉的一起放下。
"""
from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import stat
from collections.abc import Callable
from pathlib import Path

from typing import TYPE_CHECKING

from megent.aio import spawn
from megent.control.intake import safe_file_name
from megent.db import now_iso, transaction
from megent.harness.deliver import _resolve
from megent.harness.limits import FOLLOWUP_DELIVERY_CHARS
from megent.harness.turns import StepAdd, current_controls, current_mode, followup_groups
from megent.history.store import EntryKind, HistoryStore
from megent.logs import log_event
from megent.outbox import Notifier, OutgoingKind
from megent.paths import Paths
from megent.settings import Settings
from megent.tasks.store import TERMINAL, Lease, Origin, TaskConfig, TaskState as S, TaskStore, new_task_id

if TYPE_CHECKING:
    from megent.mail.learn import FileLearner

log = logging.getLogger("megent.inbox")

# 给模型看的（不进翻译文件）
from megent.prompts import builtin
from megent.prompts.builtin import NOTE_FOLLOWUP as FOLLOWUP_NOTE
from megent.prompts.builtin import NOTE_FOLLOWUP_SKIPPED as FOLLOWUP_SKIPPED
NONE = "无"
_VERIFIED, _UNVERIFIED, _NOT_DONE = "做完并核实过的：", "做完但没核实的：", "没做完的："

_COPY_CHUNK = 1024 * 1024
_COLS = "id, task_id, channel, external_id, text, files, orig_files, sent_at, route, created_at"


def _row(r: tuple) -> dict:
    files = json.loads(r[5])
    orig = json.loads(r[6])
    if len(orig) != len(files):              # 没给原名（或老数据）：当和 files 一样
        orig = list(files)
    return {"id": r[0], "task_id": r[1], "channel": r[2], "external_id": r[3], "text": r[4],
            "files": files, "orig_files": orig, "sent_at": r[7], "route": r[8], "created_at": r[9]}


class _MissingSource(Exception):
    """要复制的文件已经不在了（或者不是工作目录里的普通文件）：跳过这一个，不算复制失败。"""


def _claim(dest: Path, name: str) -> Path:
    """在 dest 里占一个没人用的名字：先试原名，再 名 (2).扩展名、名 (3).扩展名……（O_EXCL，不覆盖）。"""
    stem, suffix = Path(name).stem, Path(name).suffix
    n = 1
    while True:
        candidate = dest / (name if n == 1 else f"{stem} ({n}){suffix}")
        try:
            fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            n += 1
            continue
        os.close(fd)
        return candidate


def _copy_into(src: str, dest: Path, name: str, digest: hashlib._Hash | None = None) -> str:
    """把 src 复制进 dest，落名 name（重名就改名），返回实际文件名。给了 digest：每写一块就 update 进去，
    所以 digest 说的就是落进 dest 的那份字节。
    源文件打开时不跟随链接、不会卡在 FIFO 上；不是普通文件就当它不在了。"""
    try:
        sfd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (FileNotFoundError, NotADirectoryError):
        raise _MissingSource(src) from None
    except OSError as e:
        if e.errno == errno.ELOOP:            # 最后一段是符号链接
            raise _MissingSource(src) from None
        raise
    try:
        st = os.fstat(sfd)
        if not stat.S_ISREG(st.st_mode):
            raise _MissingSource(src)
        final = _claim(dest, name)
        try:
            with os.fdopen(os.open(final, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW), "wb") as out:
                while chunk := os.read(sfd, _COPY_CHUNK):
                    out.write(chunk)
                    if digest is not None:
                        digest.update(chunk)
            os.chmod(final, stat.S_IMODE(st.st_mode) & 0o777 | 0o600)
        except BaseException:
            final.unlink(missing_ok=True)
            raise
    finally:
        os.close(sfd)
    return final.name


def _copy_followup_files(
        old_work: Path, new_work: Path, delivered: list[dict], messages: list[dict],
        stash: Callable[[Path, str], str] | None = None,
        learned: list[tuple[str, str, str]] | None = None) -> tuple[list[str], list[list[str]], list[str]]:
    """在线程里跑：先复制交付的文件，再按话的先后复制附件。返回 (交付文件的落名, 每句话附件的落名, 没带过来的附件原名)。
    哪个源文件不在了就跳过它（记日志）；别的出错往外抛，由调用方删掉新目录。
    给了 learned：每个你发来的附件（不含交付的副本）留一份只读副本（Task 26）。副本的 sha256 是留的时候算的：
    有 m["kept"]（路由在事务之前留好的，每个附件一个 sha256 或 None）就用它，没有就在复制之前用 stash 留。
    复制时再对落进工作目录的字节算一遍 sha256，两者一样才记进 learned 为 (原文件名, 落盘文件名, sha256)；
    不一样说明文件在留和复制之间被改过，这个附件不学，文件照样带过去。"""
    got: list[str] = []
    for f in delivered:
        name = safe_file_name(os.path.basename(f.get("path") or "") or "file")
        stored = f.get("stored")
        if stored:
            src = stored                                      # 交付那一刻存的定稿副本
        else:
            r = _resolve(old_work, f.get("path") or "")       # 没有 stored 的老记录：原任务工作目录里的那份
            if r is None:
                log_event(log, "inbox.followup_file_missing", what="delivered")
                continue
            src = r[1]
        try:
            got.append(_copy_into(src, new_work, name))
        except _MissingSource:
            log_event(log, "inbox.followup_file_missing", what="delivered")
    per_message: list[list[str]] = []
    skipped: list[str] = []
    for m in messages:
        names: list[str] = []
        kept = m.get("kept")                  # 路由在事务之前留好的副本：每个附件一个 sha256，没有就是 None
        for i, (placed, orig) in enumerate(zip(m["files"], m["orig_files"])):
            r = _resolve(old_work, placed)
            if r is None:
                log_event(log, "inbox.followup_file_missing", what="attachment")
                skipped.append(orig)
                continue
            sha = None
            if learned is not None:
                if kept is not None:
                    sha = kept[i]
                elif stash is not None:
                    try:
                        sha = stash(Path(r[1]), orig)   # 在复制之前留的：之后比对的就是这些字节
                    except OSError as e:      # 没留成：这个附件不学，文件照样带过去
                        log_event(log, "inbox.learn_copy_failed", error_type=type(e).__name__)
            digest = hashlib.sha256() if sha is not None else None
            try:
                landed = _copy_into(r[1], new_work, safe_file_name(orig), digest)
            except _MissingSource:
                log_event(log, "inbox.followup_file_missing", what="attachment")
                skipped.append(orig)
                continue
            names.append(landed)
            if sha is not None:
                if digest.hexdigest() == sha:
                    learned.append((orig, landed, sha))
                else:                         # 留和复制之间文件被改过：留下的不是你发来的那份，不学
                    log_event(log, "inbox.learn_source_changed")
        per_message.append(names)
    return got, per_message, skipped


def _delivery_text(row: tuple | None, final_text: str | None, *, fast: bool = False) -> str:
    """deliveries 的三段拼起来；没有交付记录就取最后一句回复；最多 FOLLOWUP_DELIVERY_CHARS 字。
    极速任务的交付就是它的回答原文：不加"做完但没核实的"这类标签。"""
    text = ""
    if row is not None and fast:
        text = "；".join(u["text"] for u in json.loads(row[1]))
    elif row is not None:
        verified, unverified, not_done, nothing = json.loads(row[0]), json.loads(row[1]), json.loads(row[2]), row[3]
        if nothing:
            text = nothing
        else:
            parts = []
            if verified:
                parts.append(_VERIFIED + "；".join(v["text"] for v in verified))
            if unverified:
                parts.append(_UNVERIFIED + "；".join(u["text"] for u in unverified))
            if not_done:
                parts.append(_NOT_DONE + "；".join(f"{x['text']}（{x['reason']}）" for x in not_done))
            text = "。".join(parts)
    if not text:
        text = final_text or ""
    return text[:FOLLOWUP_DELIVERY_CHARS] or NONE


class _Taken(Exception):
    """建新任务的事务里发现这些话已经被别人处理了（并发的另一次 on_task_finished）：回滚。"""


class Inbox:
    def __init__(self, conn: sqlite3.Connection, tasks: TaskStore, history: HistoryStore, notifier: Notifier,
                 paths: Paths, wake: Callable[[], None]) -> None:
        self.conn = conn
        self.tasks = tasks
        self.history = history
        self.notifier = notifier
        self.paths = paths
        self.wake = wake
        self.on_followup_attachments: Callable[[int, Path, list[str]], None] | None = None
        # 你发回的文件比对（Task 26）：接线在 Task 39；没接就不留副本、不登记待办
        self.file_learner: FileLearner | None = None

    # ---- 存 ----
    def add_in_txn(self, task_id: str, channel: str, external_id: str, text: str, files: list[str],
                   sent_at: float | None, route: str, orig_files: list[str] | None = None) -> int | None:
        """调用方已开事务（和 inbound_seen 一起提交）。任务已经是终态就返回 None，调用方另做处理。"""
        orig = list(files) if orig_files is None else list(orig_files)
        if len(orig) != len(files):
            raise ValueError("orig_files must match files one to one")
        with transaction(self.conn):
            if self.tasks.get(task_id).state in TERMINAL:
                return None
            cur = self.conn.execute(
                "INSERT INTO task_inbox (task_id, channel, external_id, text, files, orig_files, sent_at, route,"
                " status, created_at) VALUES (?,?,?,?,?,?,?,?,'unread',?)",
                (task_id, channel, external_id, self.history.redactor.redact(text).text,
                 json.dumps(list(files), ensure_ascii=False), json.dumps(orig, ensure_ascii=False),
                 sent_at, route, now_iso()))
            return cur.lastrowid

    # ---- 读 ----
    def unread(self, task_id: str) -> list[dict]:
        return [_row(r) for r in self.conn.execute(
            f"SELECT {_COLS} FROM task_inbox WHERE task_id=? AND status='unread' ORDER BY id", (task_id,))]

    # ---- 钩子 ----
    def _take(self, lease: Lease, cfg: TaskConfig) -> list[dict]:
        """没读的按顺序记进对话历史、置已读；一个事务。"""
        with transaction(self.conn):
            self.tasks.validate(lease)                 # 租约过期了就一句都不取
            rows = self.unread(lease.task_id)
            inputs = []
            for m in rows:
                eid = self.history.append(cfg.session_id, EntryKind.USER_MESSAGE,
                                          {"text": m["text"], "files": m["files"]},
                                          role="user", channel=m["channel"])
                self.conn.execute(
                    "UPDATE task_inbox SET status='read', entry_id=?, read_generation=? WHERE id=?",
                    (eid, lease.generation, m["id"]))
                inputs.append({"entry_id": eid, "text": m["text"], "files": m["files"]})
        return inputs

    def step_hook(self, lease: Lease, cfg: TaskConfig) -> StepAdd | None:
        inputs = self._take(lease, cfg)
        return StepAdd(inputs=inputs, notes=[]) if inputs else None

    def end_hook(self, lease: Lease, cfg: TaskConfig, final_text: str) -> dict | None:
        """排在所有结束钩子最前面：回复刚结束又来了话，接着做。"""
        inputs = self._take(lease, cfg)
        if inputs:
            return {"action": "again", "inputs": inputs, "notes": []}
        return None

    # ---- 任务结束时 ----
    async def on_task_finished(self, task_id: str) -> str | None:
        """任务刚转 DONE 或 FAILED 时调。还有没读的：开一个接着做的新任务，返回它的编号。"""
        task = self.tasks.get(task_id)
        if task.state not in (S.DONE, S.FAILED):
            return None
        rows = self.unread(task_id)
        if not rows:
            return None
        cfg = self.tasks.config(task_id)
        drow = self.conn.execute("SELECT verified, unverified, not_done, nothing_to_do, files FROM deliveries"
                                 " WHERE task_id=?", (task_id,)).fetchone()
        delivered = json.loads(drow[4]) if drow is not None else []
        delivery = _delivery_text(drow, self.tasks.final_text(task_id), fast=task.mode == "fast")
        # 1. 文件先放进新任务的工作目录（不在事务里）；复制失败就不建、不改 rerouted，等下一次 sweep_finished
        new_id = new_task_id()
        new_root = self.paths.tasks_root / new_id
        learner = self.file_learner
        learned: list[tuple[str, str, str]] | None = [] if learner is not None else None
        try:
            old_work = self.paths.task_dirs(task_id).work
            new_work = self.paths.task_dirs(new_id).work
            files, per_message, skipped = await asyncio.to_thread(
                _copy_followup_files, old_work, new_work, delivered, rows,
                learner.stash if learner is not None else None, learned)
        except (OSError, ValueError) as e:
            log_event(log, "inbox.followup_copy_failed", task_id=task_id, error_type=type(e).__name__)
            await asyncio.to_thread(shutil.rmtree, new_root, True)
            return None
        # 2. 置 rerouted、建新任务、记历史、发消息：一个事务
        first = rows[0]
        basis = "default" if task.drawer_basis == "default_noted" else task.drawer_basis   # 原任务已经说过抽屉
        try:
            with transaction(self.conn):
                ids = [m["id"] for m in rows]
                cur = self.conn.execute(
                    f"UPDATE task_inbox SET status='rerouted' WHERE status='unread' AND id IN "
                    f"({','.join('?' * len(ids))})", ids)
                if cur.rowcount != len(ids):
                    raise _Taken()
                sid = self.history.new_session(new_id)
                settings = Settings(self.conn)
                mode = current_mode(settings)
                self.tasks.create(sid, task.title, first["channel"], inbound_sent_at=first["sent_at"],
                                  task_id=new_id, drawer=task.drawer, drawer_basis=basis, project=task.project,
                                  open_groups=followup_groups(settings, cfg, mode), prompt_version=cfg.prompt_version,
                                  origin=Origin.FOLLOWUP, follows_task=task_id,
                                  caps=settings.get("limits.task_default"),
                                  persona_id=task.persona_id, mode=mode, **current_controls(settings))
                for m, names in zip(rows, per_message):
                    eid = self.history.append(sid, EntryKind.USER_MESSAGE, {"text": m["text"], "files": names},
                                              role="user", channel=m["channel"])
                    self.conn.execute("UPDATE task_inbox SET entry_id=? WHERE id=?", (eid, m["id"]))
                    if names and self.on_followup_attachments is not None:
                        self.on_followup_attachments(m["id"], new_work, names)
                note = builtin.NOTE_FOLLOWUP.format(
                    title=task.title, delivery=delivery, files="、".join(files) if files else NONE)
                if skipped:
                    note += builtin.NOTE_FOLLOWUP_SKIPPED.format(names="、".join(skipped))
                self.history.append(sid, EntryKind.SYSTEM_NOTE, {"text": note}, role="system")
                oid = self.notifier.enqueue(new_id, OutgoingKind.TEXT, {"parts": [
                    {"text_key": "task.prefix", "params": {"title": task.title}},
                    {"text_key": "deliver.late_words", "params": {"text": "\n".join(m["text"] for m in rows)}}]},
                    purpose="notice")
                if learned and learner is not None:      # 你发回的文件的比对待办：和建新任务同一个事务
                    learner.enqueue(task_id, new_id, learned)
        except _Taken:                             # 并发的另一次已经建了：这次的目录删掉
            await asyncio.to_thread(shutil.rmtree, new_root, True)
            return None
        except BaseException:
            shutil.rmtree(new_root, True)          # 事务没提交：新目录没人用（剩下的启动时 sweep_orphans 也会清）
            raise
        log_event(log, "inbox.followup", task_id=task_id, new_task_id=new_id, messages=len(rows))
        if learned and learner is not None:       # 提交以后早点比一次（只是早点；run_forever 和启动时也会补）
            spawn(learner.run_pending(), what="file_learner")
        await self.notifier.announce(oid)
        self.wake()
        return new_id

    def on_task_cancelled(self, task_id: str) -> int:
        """被你停掉的任务：没读的全部放下，返回条数。"""
        with transaction(self.conn):
            if self.tasks.get(task_id).state is not S.CANCELLED:
                return 0
            cur = self.conn.execute("UPDATE task_inbox SET status='dropped' WHERE task_id=? AND status='unread'",
                                    (task_id,))
        if cur.rowcount:
            log_event(log, "inbox.dropped", task_id=task_id, messages=cur.rowcount)
        return cur.rowcount

    async def sweep_finished(self) -> list[str]:
        """补漏：收件箱里还有没读的、任务却已经是终态的，照 run_one 收尾时的做法补做一遍。"""
        made: list[str] = []
        rows = self.conn.execute(
            "SELECT DISTINCT task_id FROM task_inbox i JOIN tasks t ON t.id = i.task_id"
            " WHERE i.status = 'unread' AND t.state IN ('done', 'failed', 'cancelled')").fetchall()
        for (task_id,) in rows:
            try:
                if self.tasks.get(task_id).state is S.CANCELLED:
                    self.on_task_cancelled(task_id)
                else:
                    new_id = await self.on_task_finished(task_id)
                    if new_id is not None:
                        made.append(new_id)
            except Exception as e:                 # 一个任务补不上不挡住别的
                log_event(log, "inbox.sweep_failed", task_id=task_id, error_type=type(e).__name__)
        return made
