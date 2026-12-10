"""任务结束提取、"记住"工具、"记下了哪些"与撤销（第 8.6 节"什么时候提取"、"你说'记住……'"；第 3.3 节）。

- ExtractionWorker：扫描已结束、还没提取过的任务，各建一个 task 作业；逐个做 pending 的 task、rebuild 作业。
  用扫描而不靠执行器回调：任务刚结束时控制服务崩了，下次启动照样补上。
- RememberTool：agent 的"记住"工具。引用必须是本任务里你的原话逐字的一段，当场回"记下了"和撤销卡。
- NotedCommands："记下了哪些"清单和"撤销第 N 条"。

提到记录内容的发件箱正文都带 record_ids，忘掉时（Task 13）据此抹掉。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from megent.cards import Card, CardOption, CardService
from megent.db import now_iso, transaction
from megent.history.store import EntryKind, HistoryStore
from megent.i18n import t
from megent.models.gateway import ModelUnavailable
from megent.logs import log_event
from megent.memory.asklist import AskList
from megent.memory.blocks import BLOCKS
from megent.memory.checks import PERMISSION_PHRASES
from megent.memory.extract import Extractor, InputItem, Verified, items_from_entries, new_job_id
from megent.memory.recall import Recall
from megent.memory.relate import Relator
from megent.memory.store import (SEARCHABLE, Draft, MemoryStore, Record, RecordStatus, RecordType, SourceRef,
                                 SourceRole)
from megent.outbox import Notifier, OutgoingKind
from megent.tasks.store import TERMINAL, Lease, TaskConfig, TaskStore

log = logging.getLogger("megent.memory.worker")

RELATED_HITS = 10
UNDO_CARD = "undo_record"
_REBUILT = "rebuilt"           # rebuild 作业把旧记录改成 SUPERSEDED 时的理由；撤销时据此不把它恢复
QUOTE_MISMATCH = "引用对不上你的原话，没有记下。"   # 给模型看的工具结果，不是界面文字
_REMEMBER_REQUEST = re.compile(
    r"(?:^|[。！？!?\n；;])\s*(?:请\s*|帮我\s*)?(?:记住|记下|记一下|remember|please remember)"
    r"(?:\s*[:：,，]\s*|\s+|(?<=[住下]))(?P<content>[^。！？!?\n；;]+)", re.IGNORECASE)


# ---- 小结（"这次记下的"清单、"复制我"小结）----

@dataclass(frozen=True)
class Summary:
    id: str
    kind: str
    ref: str
    items: tuple[tuple[int, str], ...]
    outgoing_id: int | None


def _summary(r) -> Summary:
    return Summary(id=r[0], kind=r[1], ref=r[2], items=tuple((int(n), rid) for n, rid in json.loads(r[3])),
                   outgoing_id=r[4])


class Summaries:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def save(self, kind: str, ref: str, record_ids: list[str], outgoing_id: int | None = None) -> str:
        sid = "sm_" + uuid.uuid4().hex[:12]
        items = [[n, rid] for n, rid in enumerate(record_ids, 1)]
        with transaction(self._conn):
            self._conn.execute(
                "INSERT INTO summaries (id, kind, ref, items, outgoing_id, created_at) VALUES (?,?,?,?,?,?)",
                (sid, kind, ref, json.dumps(items), outgoing_id, now_iso()))
        return sid

    def latest(self) -> Summary | None:
        r = self._conn.execute("SELECT id, kind, ref, items, outgoing_id FROM summaries "
                               "ORDER BY rowid DESC LIMIT 1").fetchone()
        return _summary(r) if r else None

    def latest_for(self, kind: str, ref: str) -> Summary | None:
        r = self._conn.execute("SELECT id, kind, ref, items, outgoing_id FROM summaries WHERE kind=? AND ref=? "
                               "ORDER BY rowid DESC LIMIT 1", (kind, ref)).fetchone()
        return _summary(r) if r else None

    def resolve(self, n: int) -> str | None:
        s = self.latest()
        if s is None:
            return None
        return next((rid for i, rid in s.items if i == n), None)


# ---- 撤销（NotedCommands.undo 和撤销卡共用）----

def undo_record(conn: sqlite3.Connection, memory: MemoryStore, record_id: str) -> bool:
    """撤销一条新记的记录：它取代过旧记录的，旧记录恢复成 ACTIVE、valid_to 清空；然后这条 erase。
    不留"别再学回来"标记（你只是不要这一条）。已经删掉、找不到的返回 False。可在调用方的事务里调。"""
    try:
        rec = memory.get(record_id)
    except KeyError:
        return False
    if rec.status is RecordStatus.DELETED:
        return False
    with transaction(conn):
        memory.erase(f"undo:{record_id}", record_id, "undo")
        AskList(conn).void_for_record(record_id)
        if rec.supersedes is not None:
            try:
                old = memory.get(rec.supersedes)
            except KeyError:
                old = None
            if old is not None and old.status is RecordStatus.SUPERSEDED and _restorable(memory, old.id):
                r = memory.update(f"undo:{record_id}:validto", old.id, old.version, {"valid_to": None}, "undo")
                memory.set_status(f"undo:{record_id}:restore", old.id, r.version, RecordStatus.ACTIVE, "undo")
    return True


def _restorable(memory: MemoryStore, record_id: str) -> bool:
    """被 rebuild 取代的旧记录是因为来源删了才停用的，撤销新记录也不能让它回来。"""
    sup = [e for e in memory.events(record_id) if e["kind"] == f"status:{RecordStatus.SUPERSEDED}"]
    return not sup or sup[-1]["reason"] != _REBUILT


def _remembered_body(rec_content: str, drawer: str, record_id: str) -> dict:
    return {"text_key": "memory.remembered", "params": {"content": rec_content, "drawer": t(f"drawer.{drawer}")},
            "record_ids": [record_id]}


# ---- 任务结束提取 ----

_EXTRACTION_START = "stage1_task_extraction_start"


def skip_tasks_before_extraction(conn: sqlite3.Connection) -> int:
    """第一次起带提取的控制服务时调一次（Task 30）：库里已经结束的任务（阶段 0 时的）各记一个
    已做完、什么都没提取的 task 作业，ExtractionWorker 就不会去提取它们。提取要调模型、要花钱，
    这些旧任务用户没同意花。之后再调什么都不做（migration_tasks 里有标记）；之后结束的任务照常提取。"""
    states = [s.value for s in TERMINAL]
    with transaction(conn):
        conn.execute("CREATE TABLE IF NOT EXISTS migration_tasks (name TEXT PRIMARY KEY)")
        if conn.execute("SELECT 1 FROM migration_tasks WHERE name=?", (_EXTRACTION_START,)).fetchone():
            return 0
        rows = conn.execute(
            f"SELECT id FROM tasks WHERE state IN ({','.join('?' * len(states))}) AND NOT EXISTS "
            "(SELECT 1 FROM extraction_jobs j WHERE j.kind='task' AND j.ref=tasks.id)", states).fetchall()
        now = now_iso()
        for (tid,) in rows:
            conn.execute("INSERT INTO extraction_jobs (id, kind, ref, state, result, created_at, done_at) "
                         "VALUES (?, 'task', ?, 'done', ?, ?, ?)",
                         (new_job_id(), tid, json.dumps({"skipped": "before_extraction_start"}), now, now))
        conn.execute("INSERT INTO migration_tasks (name) VALUES (?)", (_EXTRACTION_START,))
    log_event(log, "extract.old_tasks_skipped", count=len(rows))
    return len(rows)


class ExtractionWorker:
    def __init__(self, conn: sqlite3.Connection, extractor: Extractor, history: HistoryStore, tasks: TaskStore,
                 notifier: Notifier, summaries: Summaries, recall: Recall, memory: MemoryStore,
                 rebuild_items: Callable[[str], tuple[list[InputItem], str] | None] | None = None) -> None:
        self._conn = conn
        self._extractor = extractor
        self._history = history
        self._tasks = tasks
        self._notifier = notifier
        self._summaries = summaries
        self._recall = recall
        self._memory = memory
        self._rebuild_items = rebuild_items

    def enqueue_finished_tasks(self) -> int:
        states = [s.value for s in TERMINAL]
        with transaction(self._conn):
            rows = self._conn.execute(
                f"SELECT id FROM tasks WHERE state IN ({','.join('?' * len(states))}) AND NOT EXISTS "
                "(SELECT 1 FROM extraction_jobs j WHERE j.kind='task' AND j.ref=tasks.id) ORDER BY created_at, rowid",
                states).fetchall()
            for (tid,) in rows:
                self._extractor.new_job("task", tid)
        return len(rows)

    async def run_once(self) -> int:
        jobs = self._conn.execute(
            "SELECT id, kind, ref FROM extraction_jobs WHERE state='pending' AND kind IN ('task', 'rebuild') "
            "ORDER BY created_at, rowid").fetchall()
        n = 0
        for job_id, kind, ref in jobs:
            n += 1
            try:
                if kind == "task":
                    await self._task_job(job_id, ref)
                else:
                    await self._rebuild_job(job_id, ref)
            except Exception as e:      # CancelledError 不是 Exception，照常往外抛
                if isinstance(e, ModelUnavailable) and e.cause in {"paused", "budget"}:
                    continue  # The durable job stays pending until the next poll.
                log_event(log, "extract.job_failed", job_id=job_id, kind=kind, error_type=type(e).__name__)
                with transaction(self._conn):
                    self._conn.execute("UPDATE extraction_jobs SET state='failed', done_at=? "
                                       "WHERE id=? AND state='pending' AND result IS NULL",
                                       (now_iso(), job_id))
        return n

    async def run_forever(self, wakeup: asyncio.Event, poll_s: float = 5.0) -> None:
        while True:
            try:
                self.enqueue_finished_tasks()
                await self.run_once()
            except Exception as e:
                log_event(log, "extract.loop_error", error_type=type(e).__name__)
            try:
                await asyncio.wait_for(wakeup.wait(), poll_s)
            except TimeoutError:
                pass
            wakeup.clear()

    def _finish(self, job_id: str, result: dict | None = None) -> None:
        with transaction(self._conn):
            self._conn.execute(
                "UPDATE extraction_jobs SET state='done', raw=NULL, result=?, done_at=? WHERE id=?",
                (json.dumps(result or {}), now_iso(), job_id))

    def _complete(self, job_id: str) -> None:
        self._conn.execute("UPDATE extraction_jobs SET state='done', done_at=? WHERE id=?", (now_iso(), job_id))

    # -- task 作业 --

    async def _task_job(self, job_id: str, task_id: str) -> None:
        task = self._tasks.get(task_id)
        session = task.session_id
        row = self._conn.execute("SELECT entry_id FROM extract_cursor WHERE session_id=?", (session,)).fetchone()
        cursor = row[0] if row else 0
        entries = [e for e in self._history.path_to_root(session) if e.id > cursor]
        items = items_from_entries(e for e in entries if not (e.kind is EntryKind.USER_MESSAGE and e.channel == "schedule"))
        yours = [it.text for it in items if it.who == "you" and it.text]
        if not yours:
            self._finish(job_id)
            return
        drawer = str(task.drawer)
        persona = task.persona_id
        related = self._related(task_id, drawer, yours, persona=persona)
        out = await self._extractor.run(job_id, mode="conversation", items=items, related=related,
                                        drawer=drawer, ask_guesses=True, defer_finish=True, persona=persona)
        last = max(e.id for e in entries)
        oids: list[int] = []
        with transaction(self._conn):
            noted = list(dict.fromkeys([*out.created, *out.updated]))
            live = {rec.id for rec in self._memory.get_many(noted)
                    if rec.status in SEARCHABLE and rec.drawer in (drawer, "both")}
            noted = [rid for rid in noted if rid in live]
            self._conn.execute(
                "INSERT INTO extract_cursor (session_id, entry_id) VALUES (?, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET entry_id=excluded.entry_id", (session, last))
            if noted:
                oid = self._notifier.enqueue(task_id, OutgoingKind.TEXT,
                                             {"text_key": "memory.noted_count", "params": {"count": len(noted)},
                                              "record_ids": noted})
                self._summaries.save("noted", task_id, list(dict.fromkeys(rid for rid in out.created if rid in live)), oid)
                oids.append(oid)
            if out.permission_hint:
                oids.append(self._notifier.enqueue(task_id, OutgoingKind.TEXT,
                                                   {"text_key": "memory.permission_hint", "params": {}}))
            self._complete(job_id)
        for oid in oids:
            await self._notifier.announce(oid)

    def _related(self, task_id: str, drawer: str, texts: list[str], *, persona: str = "pe_me") -> list[Record]:
        injected: list[str] = []
        for (hits,) in self._conn.execute("SELECT hits FROM recall_log WHERE task_id=? ORDER BY id", (task_id,)):
            for h in json.loads(hits):
                if h.get("stage") == "injected" and isinstance(h.get("id"), str):
                    injected.append(h["id"])
        recs = self._memory.get_many(dict.fromkeys(injected))
        recs += self._recall.memory_hits(drawer, texts, limit=RELATED_HITS, persona=persona)
        seen: dict[str, Record] = {}
        for r in recs:
            if r.status in SEARCHABLE and r.persona_id == persona:
                seen.setdefault(r.id, r)
        return list(seen.values())

    # -- rebuild 作业（Task 13 建的）--

    async def _rebuild_job(self, job_id: str, record_id: str) -> None:
        if self._rebuild_items is None:
            self._finish(job_id)
            return
        try:
            old = self._memory.get(record_id)
        except KeyError:
            self._finish(job_id)
            return
        if old.status is not RecordStatus.DISABLED:      # 已经忘掉、已经恢复或已经重建过：不再动
            self._finish(job_id)
            return
        got = self._rebuild_items(record_id)
        if got is None:                                   # 证据不够：保持 DISABLED
            self._finish(job_id)
            return
        items, drawer = got
        mode = "conversation" if all(it.ref.startswith("e") for it in items) else "material"
        out = await self._extractor.run(job_id, mode=mode, items=items, related=[], drawer=drawer,
                                        ask_guesses=True, force_new=True, defer_finish=True, persona=old.persona_id)
        with transaction(self._conn):
            old = self._memory.get(record_id)
            created = [rec for rec in self._memory.get_many(out.created)
                       if rec.status in SEARCHABLE and rec.drawer == old.drawer]
            self._complete(job_id)
            if old.status is not RecordStatus.DISABLED or not created:
                return
            self._memory.set_status(f"{job_id}:rebuild:sup", record_id, old.version, RecordStatus.SUPERSEDED,
                                    _REBUILT)
            for new in created:
                nid = new.id
                if new.supersedes is None:
                    self._memory.update(f"{job_id}:rebuild:link:{nid}", nid, new.version,
                                        {"supersedes": record_id}, _REBUILT)


# ---- "记住"工具 ----

class RememberTool:
    def __init__(self, conn: sqlite3.Connection, history: HistoryStore, memory: MemoryStore, relator: Relator,
                 notifier: Notifier, cards: CardService, summaries: Summaries) -> None:
        self._conn = conn
        self._history = history
        self._memory = memory
        self._relator = relator
        self._notifier = notifier
        self._cards = cards
        self._summaries = summaries
        cards.on_answer(UNDO_CARD, self._on_undo_card)

    def _on_undo_card(self, card: Card, option_id: str) -> list[int]:
        rid = card.data.get("record_id")
        if option_id == "undo" and isinstance(rid, str):
            undo_record(self._conn, self._memory, rid)
        return []

    async def __call__(self, lease: Lease, cfg: TaskConfig, args: dict) -> str:
        quote = args["quote"]
        # 只记录用户明确要求记下的原话，模型只负责定位和分类。
        content = quote.strip().strip("。.!！ ")
        if (not content or args["content"].strip().strip("。.!！ ") != content
                or any(p.casefold() in content.casefold() for p in PERMISSION_PHRASES)):
            return QUOTE_MISMATCH
        found = None
        for e in self._history.path_to_root(cfg.session_id):
            if e.kind is EntryKind.USER_MESSAGE and not e.deleted:
                for directive in _REMEMBER_REQUEST.finditer(e.content.get("text") or ""):
                    payload = directive["content"]
                    pos = payload.find(quote)
                    if pos >= 0 and payload.strip().strip("。.!！ ") == content:
                        found = (e.id, directive.start("content") + pos)
        if found is None:
            return QUOTE_MISMATCH
        entry_id, pos = found
        # 2. 拼 Draft
        block = args["block"]
        sub_item = args.get("sub_item")
        if sub_item not in BLOCKS.get(block, ()):
            sub_item = None
        drawer = str(cfg.drawer)
        draft = Draft(type=RecordType(args["type"]), content=content, drawer=drawer, block=block,
                      sources=(SourceRef(kind="entry", role=SourceRole.USER, char_start=pos,
                                         char_end=pos + len(quote), entry_id=entry_id),),
                      quotes=(quote,), sub_item=sub_item, status=RecordStatus.ACTIVE, confirmed=True,
                      persona_id=cfg.persona_id)
        # 3. 放进记忆
        job_id = new_job_id()
        with transaction(self._conn):
            self._conn.execute(
                "INSERT INTO extraction_jobs (id, kind, ref, state, created_at) VALUES (?,?,?,?,?)",
                (job_id, "remember", lease.task_id, "pending", now_iso()))
        placed = await self._relator.place(
            job_id, Verified(n=0, draft=draft, relation="new", related_id=None, self_description=False,
                             principle=None, ref=f"e{entry_id}"), True)
        with transaction(self._conn):
            self._conn.execute(
                "UPDATE extraction_jobs SET state='done', result=?, done_at=? WHERE id=?",
                (json.dumps({"placed": placed.kind, "record_id": placed.record_id, "reason": placed.reason}),
                 now_iso(), job_id))
        if placed.kind == "dropped" or placed.record_id is None:
            return f"没有记下（{placed.reason or 'invalid'}）。"
        rid = placed.record_id
        rec = self._memory.get(rid)
        is_new = placed.kind in {"created", "disputed"}
        # 4、5. 一个事务里：文字、撤销卡（只给新记的）、小结
        with transaction(self._conn):
            oids = [self._notifier.enqueue(lease.task_id, OutgoingKind.TEXT,
                                           _remembered_body(rec.content, rec.drawer, rid))]
            if is_new:
                _cid, card_oid = self._cards.create_in_txn(
                    lease.task_id, UNDO_CARD, {"text_key": "memory.undo", "params": {}},
                    [CardOption("undo", label_key="memory.undo")], data={"record_id": rid})
                oids.append(card_oid)
                self._summaries.save("noted", lease.task_id, [rid], oids[0])
        for oid in oids:
            await self._notifier.announce(oid)
        if is_new:
            await self._cards.push("home.changed", {})
        return f"已记下：#{rid}"


# ---- "记下了哪些"、"撤销第 N 条" ----

class NotedCommands:
    def __init__(self, conn: sqlite3.Connection, memory: MemoryStore, notifier: Notifier,
                 summaries: Summaries) -> None:
        self._conn = conn
        self._memory = memory
        self._notifier = notifier
        self._summaries = summaries

    async def list_latest(self, task_id: str | None) -> int:
        latest = self._summaries.latest()
        s = self._summaries.latest_for("noted", task_id) if task_id is not None else latest
        lines: list[str] = []
        shown: list[str] = []
        if s is not None:
            by_id = {r.id: r for r in self._memory.get_many([rid for _, rid in s.items])}
            for n, rid in s.items:
                rec = by_id.get(rid)
                if rec is None or rec.status not in SEARCHABLE:
                    continue
                lines.append(t("memory.item_line", n=n, block=t(f"map.{rec.block}"), content=rec.content,
                               drawer=t(f"drawer.{rec.drawer}")))
                shown.append(rid)
        if not lines:
            await self._notifier.say(task_id, OutgoingKind.TEXT, {"text_key": "copyme.nothing_learned",
                                                                  "params": {}})
            return 0
        text = "\n".join([t("memory.noted_header"), *lines])
        with transaction(self._conn):
            oid = self._notifier.enqueue(task_id, OutgoingKind.TEXT, {"text": text, "record_ids": shown})
            if latest is not None and s is not None and s.id != latest.id:
                # 你看到的这份成为"最近一份"，之后的"第 N 条"按它编号
                self._summaries.save(s.kind, s.ref, [rid for _, rid in s.items], oid)
        await self._notifier.announce(oid)
        return len(lines)

    async def undo(self, n: int) -> bool:
        rid = self._summaries.resolve(n)
        if rid is None:
            return False
        if not undo_record(self._conn, self._memory, rid):
            return False
        await self._notifier.say(None, OutgoingKind.TEXT, {"text_key": "memory.undone", "params": {"n": n}})
        return True
