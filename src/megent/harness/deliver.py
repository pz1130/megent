"""交付工具（第 7.8 节"如实交付"、第 3.3 节"交付"、第 7.13 节"到点发现没东西可做"）。

任务"完成"只能经这里：三段（做完并核实过的 / 做完但没核实的 / 没做完的），"核实过的"每一项引用的
工具记录由控制服务核对；附件在交付这一刻各存一份定稿副本，之后发送、打开都只认这份副本。
agent 没交付就想结束：提醒一次，再不交付就算没做完。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import stat
from collections.abc import Callable
from pathlib import Path

from agentscope.message import ToolResultState

from megent.aio import spawn
from megent.control.intake import safe_file_name
from megent.db import now_iso, transaction
from megent.cards import CardOption
from megent.harness.ask import QUESTION_CARD, AskService
from megent.harness.calls import ToolCallLog
from megent.harness.limits import NUDGES_BEFORE_FAIL
from megent.harness.turns import Parked, is_harness2
from megent.history.store import EntryKind, HistoryStore
from megent.i18n import t
from megent.logs import log_event
from megent.outbox import Notifier, OutgoingKind
from megent.hostrun.notes import map_legacy_path
from megent.paths import Paths
from megent.tasks.store import Lease, TaskConfig, TaskState as S, TaskStore
from megent.tools.service_tools import ToolOutcome

log = logging.getLogger("megent.deliver")

# 给模型看的（不进翻译文件）
from megent.prompts import builtin
from megent.prompts.builtin import NOTE_NUDGE as NUDGE_NOTE
CARD_OPEN = "还有一张问题卡在等用户回答。等回答，或者把这件事写进 not_done 再交付。"
ONLY_ALONE = "nothing_to_do 只能单独用。"
EMPTY = "交付是空的。"
OUTSIDE = "这些附件不在工作目录里：{names}"
COPY_FAILED = "附件没存成（{error}），这次没有交付。"
DELIVERED = "已交付。"

_COPY_CHUNK = 1024 * 1024


class Footer:
    """交付消息末尾的几行：数字都来自记录，不信 agent 自己说的。"""

    def __init__(self, conn: sqlite3.Connection, *, notes_written: Callable[[str], int] = lambda task_id: 0) -> None:
        self._conn = conn
        self._notes_written = notes_written
        # 额外的行（装了什么、跳过的定时任务、换了提示……）：各任务往里加；返回 None 就不加
        self.extra: list[Callable[[str], dict | None]] = []

    def noted(self, task_id: str) -> int:
        rows = self._conn.execute("SELECT items FROM summaries WHERE kind='noted' AND ref=?", (task_id,)).fetchall()
        return sum(len(json.loads(r[0])) for r in rows)

    def referenced(self, task_id: str) -> tuple[int, int, int]:
        """(记忆, 习惯, 笔记)：上下文账本里这个任务各有几条。"""
        counts = dict(self._conn.execute(
            "SELECT kind, count(*) FROM context_ledger WHERE task_id=? AND kind IN ('memory','habit','note') "
            "GROUP BY kind", (task_id,)).fetchall())
        return (counts.get("memory", 0), counts.get("habit", 0), counts.get("note", 0))

    def notes_written(self, task_id: str) -> int:
        return self._notes_written(task_id)

    def lines(self, task_id: str) -> list[dict]:
        m, h, k = self.referenced(task_id)
        out = [{"text_key": "deliver.noted", "params": {"n": self.noted(task_id)}},
               {"text_key": "deliver.referenced", "params": {"m": m, "h": h, "k": k}}]
        n = self.notes_written(task_id)
        if n > 0:
            out.append({"text_key": "deliver.notes_written", "params": {"n": n}})
        for fn in list(self.extra):
            try:
                line = fn(task_id)
            except Exception as e:           # 一行算不出来不能挡住交付
                log_event(log, "deliver.footer_line_failed", task_id=task_id, error_type=type(e).__name__)
                continue
            if line is not None:
                out.append(line)
        return out


# ---- 附件 ----

def _resolve(work: Path, given: str) -> tuple[str, str] | None:
    """agent 给的路径 → (工作目录里的相对路径, 真实绝对路径)；不合格返回 None。"""
    if not given or "\x00" in given:
        return None
    mapped = map_legacy_path(given, work)
    try:
        root_real = work.resolve()
        root_raw = Path(os.path.abspath(work))
        cand_raw = Path(os.path.abspath(mapped)) if os.path.isabs(mapped) else Path(os.path.abspath(work / mapped))
        rel_literal: Path | None = None
        for base in (root_real, root_raw):
            if cand_raw.is_relative_to(base) and cand_raw != base:
                rel_literal = cand_raw.relative_to(base)
                break
        if rel_literal is None or not rel_literal.parts or ".." in rel_literal.parts:
            return None
        cur = root_real
        for part in rel_literal.parts:
            cur = cur / part
            if cur.is_symlink():
                return None
        real = cur.resolve()
        if real == root_real or not real.is_relative_to(root_real):
            return None
        if not os.path.isfile(real):
            return None
    except (ValueError, OSError):
        return None
    return rel_literal.as_posix(), str(real)


def _claim(dest: Path, n: int, name: str) -> tuple[int, Path]:
    """占一个还没人用的 <序号>-<名字>（O_EXCL：并发的两次交付不会写到同一个文件上）。"""
    while True:
        n += 1
        final = dest / f"{n}-{name}"
        try:
            fd = os.open(final, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            continue
        os.close(fd)
        return n, final


def _copy_one(src: str, final: Path, checkpoint: Callable[[], None] | None = None) -> str:
    """先写临时文件再改名；边复制边算 sha256。源文件不是普通文件（中途被换成链接等）就报错。"""
    tmp = final.with_name(f".{final.name}.{secrets.token_hex(4)}.tmp")
    h = hashlib.sha256()
    # O_NONBLOCK：检查之后被换成 FIFO 也不会卡在 open/read 上；下面的 S_ISREG 把它挡掉
    sfd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(sfd).st_mode):
            raise OSError("not a regular file")
        dfd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(dfd, "wb") as out:
                while chunk := os.read(sfd, _COPY_CHUNK):
                    if checkpoint is not None:
                        checkpoint()
                    h.update(chunk)
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, final)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    finally:
        os.close(sfd)
    return h.hexdigest()


def _copy_all(dest: Path, items: list[tuple[str, str]],
              checkpoint: Callable[[], None] | None = None) -> list[dict]:
    """在线程里跑：每个附件存一份定稿副本。中途出错就把这次已经做下的都删掉再抛。"""
    dest.mkdir(parents=True, exist_ok=True)
    os.chmod(dest, 0o700)
    made: list[Path] = []
    out: list[dict] = []
    try:
        n = 0
        for rel, real in items:
            name = os.path.basename(rel)
            n, final = _claim(dest, n, safe_file_name(name))
            made.append(final)
            fp = _copy_one(real, final, checkpoint)
            out.append({"path": rel, "name": name, "fingerprint": fp, "stored": str(final)})
    except BaseException:
        _remove(made)
        raise
    return out


async def _copy_shielded(dest: Path, items: list[tuple[str, str]]) -> list[dict]:
    """在线程里复制定稿副本。被取消时线程还在跑：等它做完再把做下的副本删掉，不留没用的文件。"""
    job = asyncio.ensure_future(asyncio.to_thread(_copy_all, dest, items))
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        job.add_done_callback(
            lambda f: _remove(c["stored"] for c in f.result())
            if not f.cancelled() and f.exception() is None else None)
        raise


def _remove(paths) -> None:
    for p in paths:
        try:
            Path(p).unlink(missing_ok=True)
        except OSError as e:
            log_event(log, "deliver.copy_cleanup_failed", error_type=type(e).__name__)


_NAME_BEFORE = r"(?<![A-Za-z0-9_./-])"
_NAME_AFTER = r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9])"
_DOT_SLASH = re.compile(_NAME_BEFORE + r"\./")


def named_files(text: str, candidates: list[str]) -> list[str]:
    """极速交付：回答里写到了的文件（完整相对路径或文件名）。前后不能紧挨着英文文件名字符；
    长名字先认，被它占掉的那段不再算给更短的名字（"年度报告.md" 不会顺带附上 "报告.md"）。保持 candidates 的顺序。
    写成 "./天气.md" 也算（先去掉开头的 "./"）。"""
    text = _DOT_SLASH.sub("", text)
    names = sorted({(n, c) for c in candidates for n in (c, os.path.basename(c)) if n},
                   key=lambda nc: -len(nc[0]))
    taken: list[tuple[int, int]] = []
    hit: set[str] = set()
    for name, cand in names:
        for m in re.finditer(_NAME_BEFORE + re.escape(name) + _NAME_AFTER, text):
            if any(a <= m.start() and m.end() <= b for a, b in taken):
                continue
            taken.append(m.span())
            hit.add(cand)
    return [c for c in candidates if c in hit]


_ATTACH_LINE = re.compile(r"^[ \t]*\**[ \t]*(?:附件|Attachments?|Files?)[ \t]*\**[ \t]*[:：][ \t]*\**(.*?)[ \t]*$",
                          re.MULTILINE | re.IGNORECASE)


def split_attachments(text: str) -> tuple[str, str]:
    """极速回答末尾的"附件：a.md、b.md"行：返回 (去掉这些行的回答, 这些行里写的文件名)。
    没有这一行就不发文件——回答里只是提到的文件不算。去掉以后回答空了就保留原文。"""
    names = [m.group(1) for m in _ATTACH_LINE.finditer(text)]
    if not names:
        return text, ""
    body = _ATTACH_LINE.sub("", text).strip()
    return (body or text), "\n".join(names)


def _record_why(rec, task_id: str) -> str | None:
    if rec is None:
        return "no_such_record"
    if rec.task_id != task_id:
        return "other_task"
    if rec.outcome == "ok":
        return None
    if rec.outcome in ("pending", "running"):
        return "unfinished_record"
    if rec.outcome in ("refused", "not_open"):
        return "refused_record"
    return "failed_record"


class DeliverService:
    def __init__(self, conn: sqlite3.Connection, tasks: TaskStore, history: HistoryStore, calls: ToolCallLog,
                 notifier: Notifier, paths: Paths, ask: AskService, footer: Footer,
                 wake: Callable[[], None]) -> None:
        self._conn = conn
        self._tasks = tasks
        self._history = history
        self._calls = calls
        self._notifier = notifier
        self._paths = paths
        self._ask = ask
        self._footer = footer
        self._wake = wake
        # 交付的每个附件在交付的事务里登记成草稿，等你发回的版本（Task 26；接线在 Task 39）
        self.drafts_out_file: Callable[[str, object, str, str], object] | None = None
        self.blockers: list[Callable[[str], str | None]] = []

    # ---- 核对 ----
    def _why(self, task_id: str, records: list[int]) -> str | None:
        for rid in records:
            why = _record_why(self._calls.get(rid), task_id)
            if why is not None:
                return why
        return None

    # ---- 交付消息 ----
    def _body(self, task_id: str, verified: list[dict], unverified: list[dict], not_done: list[dict],
              nothing_to_do: str | None) -> dict:
        title = self._tasks.get(task_id).title
        if nothing_to_do:
            return {"parts": [{"text_key": "task.prefix", "params": {"title": title}}, {"text": nothing_to_do}]}
        parts: list[dict] = [{"text_key": "task.prefix", "params": {"title": title}}]
        if verified:
            parts.append({"text_key": "deliver.verified"})
            parts += [{"text": f"· {v['text']}"} for v in verified]
        if unverified:
            parts.append({"text_key": "deliver.unverified"})
            parts += [{"text": f"· {u['text']}" + (t("deliver.moved") if u["why"] else "")} for u in unverified]
        if not_done:
            parts.append({"text_key": "deliver.not_done"})
            parts += [{"text": f"· {x['text']} — {x['reason']}"} for x in not_done]
        parts += self._footer.lines(task_id)
        return {"parts": parts}

    # ---- 工具 ----
    async def tool(self, lease: Lease, cfg: TaskConfig, args: dict, record_id: int | None) -> ToolOutcome:
        task_id = lease.task_id
        for blocker in list(self.blockers):
            msg = blocker(task_id)
            if msg:
                return ToolOutcome(msg, ToolResultState.ERROR)
        # 1. 有没回答的问题卡
        if self._ask.open_card(task_id) is not None:
            return ToolOutcome(CARD_OPEN, ToolResultState.ERROR)
        # 2. 形状
        nothing = args.get("nothing_to_do")
        if nothing and any(args.get(k) for k in ("verified", "unverified", "not_done", "files")):
            return ToolOutcome(ONLY_ALONE, ToolResultState.ERROR)
        if not nothing and not any(args.get(k) for k in ("verified", "unverified", "not_done")):
            return ToolOutcome(EMPTY, ToolResultState.ERROR)
        # 3. 附件：先全部检查，有一个不合格就什么都不交
        work = self._paths.task_dirs(task_id).work
        given = list(args.get("files") or [])
        resolved = [(g, _resolve(work, g)) for g in given]
        bad = [g for g, r in resolved if r is None]
        if bad:
            return ToolOutcome(OUTSIDE.format(names="、".join(bad)), ToolResultState.ERROR)
        # 4. 逐项核对 verified
        verified: list[dict] = []
        unverified: list[dict] = [{"text": s, "why": None} for s in args.get("unverified") or []]
        for v in args.get("verified") or []:
            why = self._why(task_id, v["records"])
            if why is None:
                verified.append({"text": v["text"], "records": list(v["records"])})
            else:
                unverified.append({"text": v["text"], "why": why})
        not_done = [{"text": x["text"], "reason": x["reason"]} for x in args.get("not_done") or []]
        # 3（续）. 定稿副本：在线程里复制（这时没有事务开着）。被取消就等复制做完再删掉
        files: list[dict] = []
        if resolved:
            try:
                files = await _copy_shielded(self._paths.delivered_root / task_id, [r for _, r in resolved])
            except OSError as e:
                log_event(log, "deliver.copy_failed", task_id=task_id, error_type=type(e).__name__)
                return ToolOutcome(COPY_FAILED.format(error=type(e).__name__), ToolResultState.ERROR)
        stored = [f["stored"] for f in files]

        def commit() -> list[int]:
            return self._commit(task_id, self._body(task_id, verified, unverified, not_done, nothing),
                                verified, unverified, not_done, nothing, files)

        def discard() -> None:
            _remove(stored)

        async def after() -> None:
            self._wake()

        return ToolOutcome(DELIVERED, commit=commit, after=after, discard=discard if stored else None)

    def _commit(self, task_id: str, body: dict, verified: list[dict], unverified: list[dict],
                not_done: list[dict], nothing: str | None, files: list[dict]) -> list[int]:
        """交付的落库（调用方开事务）：消息、附件入发件箱，记 deliveries，任务转 DONE。返回要 announce 的消息编号。"""
        state = self._tasks.get(task_id).state
        if state is not S.RUNNING:                # 中途被暂停等：这次交付不算，agent 停下
            raise Parked(state.value)
        # 没发出去的进度汇报已经被交付盖过了
        self._conn.execute(
            "UPDATE outbox SET status='void', void_reason='superseded' WHERE status='pending' AND "
            "outgoing_id IN (SELECT id FROM outgoing WHERE task_id=? AND purpose='progress')", (task_id,))
        self._conn.execute(
            "UPDATE outgoing SET push_after=NULL, push_resolved=1"
            " WHERE task_id=? AND purpose='progress' AND push_after IS NOT NULL",
            (task_id,))
        oid = self._notifier.enqueue(task_id, OutgoingKind.TEXT, body, purpose="delivery")
        oids = [oid] + [self._notifier.enqueue(task_id, OutgoingKind.FILE,
                                               {"name": f["name"], "path": f["stored"]}) for f in files]
        self._conn.execute(
            "INSERT INTO deliveries (task_id, verified, unverified, not_done, files, nothing_to_do, "
            "outgoing_id, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (task_id, json.dumps(verified, ensure_ascii=False), json.dumps(unverified, ensure_ascii=False),
             json.dumps(not_done, ensure_ascii=False),
             json.dumps([{"path": f["path"], "fingerprint": f["fingerprint"], "stored": f["stored"]}
                         for f in files], ensure_ascii=False),
             nothing, oid, now_iso()))
        if self.drafts_out_file is not None:
            drawer = self._tasks.get(task_id).drawer
            for f in files:
                self.drafts_out_file(task_id, drawer, f["name"], f["fingerprint"])
        self._tasks.transition(task_id, S.DONE, "delivered")
        self._tasks.mark_delivered(task_id)
        return oids

    # ---- 结束钩子 ----
    def _nudge(self, cfg: TaskConfig, task_id: str, note: str) -> dict:
        with transaction(self._conn):
            self._history.append(cfg.session_id, EntryKind.SYSTEM_NOTE, {"text": note}, role="system")
            self._conn.execute("UPDATE tasks SET nudged = nudged + 1, updated_at=? WHERE id=?",
                               (now_iso(), task_id))
        return {"action": "again", "inputs": [], "notes": [note]}

    def _fail_no_delivery(self, task_id: str, final_text: str, *, fast: bool = False) -> dict:
        reason = (t("task.reason.fast_no_answer") if fast
                  else t("task.reason.no_delivery", text=(final_text or "")[:500]))
        with transaction(self._conn):
            self._tasks.transition(task_id, S.FAILED, "no_delivery")
            oid = self._notifier.enqueue(task_id, OutgoingKind.TEXT,
                                         {"text_key": "task.failed", "params": {"reason": reason}})
        spawn(self._notifier.announce(oid), what="deliver.no_delivery")
        self._wake()
        return {"action": "exit"}

    def end_hook(self, lease: Lease, cfg: TaskConfig, final_text: str) -> dict | None:
        """排在 AskService.end_hook 后面：没交付就想结束，提醒一次；再不交付就算没做完。极速任务归 fast_end_hook 管。"""
        if cfg.mode == "fast" or not is_harness2(cfg.prompt_version):
            return None
        task_id = lease.task_id
        if self._tasks.get(task_id).nudged < NUDGES_BEFORE_FAIL:
            return self._nudge(cfg, task_id, builtin.NOTE_NUDGE)
        return self._fail_no_delivery(task_id, final_text)

    async def _park_for_card(self, task_id: str) -> dict:
        """极速任务想结束时还有电脑操作卡在等批：不判失败，发一张问题卡停下来等用户（批完点继续再交付）。"""
        options = [CardOption(id="continue", label_key="question.fast_card_wait.continue"),
                   CardOption(id="pause", label_key="question.stuck.option_pause")]
        with transaction(self._conn):
            _, oid = self._ask.cards.create_in_txn(
                task_id, QUESTION_CARD,
                {"parts": [{"text_key": "question.fast_card_wait"}, {"text_key": "question.free_text"}]},
                options, data={"question": t("question.fast_card_wait"), "free_text": True, "delivered": False})
            self._tasks.park(task_id, S.WAITING_ANSWER, "fast_card_wait")
        await self._ask.cards.notifier.announce(oid)
        self._wake()
        return {"action": "exit"}

    async def fast_end_hook(self, lease: Lease, cfg: TaskConfig, final_text: str) -> dict | None:
        """极速任务：模型的文字回答就是交付；回答最后"附件："那行写到的、本任务改过的工作目录文件作为附件。"""
        if cfg.mode != "fast":
            return None
        task_id = lease.task_id
        for blocker in list(self.blockers):
            msg = blocker(task_id)
            if msg:
                return await self._park_for_card(task_id)
        text = (final_text or "").strip()
        if not text:
            return self._fail_no_delivery(task_id, final_text, fast=True)
        text, attach = split_attachments(text)
        work = self._paths.task_dirs(task_id).work
        items = []
        for rel in named_files(attach, self._calls.changed_files(task_id)) if attach else []:
            resolved = _resolve(work, rel)
            if resolved is not None and os.path.isfile(resolved[1]):
                items.append(resolved)
        files: list[dict] = []
        if items:
            try:
                files = await _copy_shielded(self._paths.delivered_root / task_id, items)
            except OSError as e:
                log_event(log, "deliver.fast_copy_failed", task_id=task_id, error_type=type(e).__name__)
        title = self._tasks.get(task_id).title
        body = {"parts": [{"text_key": "task.prefix", "params": {"title": title}}, {"text": text}]
                + self._footer.lines(task_id)}
        try:
            with transaction(self._conn):
                oids = self._commit(task_id, body, [], [{"text": text, "why": None}], [], None, files)
                self._tasks.set_final_text(task_id, final_text)    # 被暂停（_commit 抛 Parked）就不存
        except BaseException:
            _remove(f["stored"] for f in files)
            raise
        for oid in oids:
            await self._notifier.announce(oid)
        self._wake()
        return {"action": "exit"}
