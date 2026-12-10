"""任务结束摘要（第 8.5 节"上次任务摘要"、第 8.6 节、第 7.13 节；Task 20）。

任务结束（做完、没做完、停下）以后，后台模型按这个任务的对话记录写一条摘要：做了什么、停在哪里、还有什么没定。
开工时只在同一个项目、或者你说"接着上次"时推进第 ② 层（Recall.summary_for）；定时任务按 schedule_id 取上一次的。

摘要只是证据：不进记忆、不改权限，里面像指令的文字不执行。模型的输出不可信：按 SUMMARY_SCHEMA 校验，
依据编号只留这个任务会话里没删的。忘掉对话记录时，用到它的摘要整行删掉（drop_summaries_for_entries，
登记在 forget_stage2.stage2_drops 的 entry_drops 里），连同第 ② 层说明里的那一行；之后按剩下的记录重写。
日志只记编号和数字，不记摘要和对话的正文。
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from collections.abc import Callable, Iterable

from megent.db import now_iso, transaction
from megent.harness.limits import SUMMARY_INPUT_CHARS, SUMMARY_RETRY_S, SUMMARY_TOOL_RESULT_CHARS
from megent.history.store import EntryKind
from megent.i18n import command_search, t
from megent.logs import log_event
from megent.memory.recall import Scope, drop_from_layer2
from megent.models.background import BadModelOutput, BgBackoff
from megent.models.gateway import ModelUnavailable
from megent.personas import DEFAULT_PERSONA
from megent.prompts.templates import load
from megent.tasks.store import TERMINAL, schedule_of

log = logging.getLogger("megent.harness.summary")

SUMMARY_SCHEMA = {"type": "object", "required": ["done", "stopped_at", "open_points", "source_entry_ids"],
                  "additionalProperties": False,
                  "properties": {"done": {"type": "string", "maxLength": 600},
                                 "stopped_at": {"type": "string", "maxLength": 300},
                                 "open_points": {"type": "string", "maxLength": 400},
                                 "source_entry_ids": {"type": "array", "items": {"type": "integer"},
                                                      "maxItems": 20}}}

TEMPLATE_ID = "task_summary"
# 给模型看的（不进翻译文件）
_OMITTED = "……（中间省略了 {n} 条对话记录）……"

_TERMINAL = tuple(sorted(s.value for s in TERMINAL))
_LEGACY = ("stage0-1", "stage1-1")
# 喂给模型的记录种类；第 ② 层的 SYSTEM_NOTE（开工时推的记忆、笔记、上次摘要）是召回来的，不是这个任务的对话，不喂
_FED = (EntryKind.USER_MESSAGE, EntryKind.MODEL_TEXT, EntryKind.TOOL_RESULT, EntryKind.SYSTEM_NOTE)
_TALK = (EntryKind.USER_MESSAGE, EntryKind.MODEL_TEXT, EntryKind.TOOL_RESULT)   # 至少还有一条这些才写
_NOT_LAYER2 = "NOT (kind='system_note' AND COALESCE(json_type(content,'$.layer2'),'')='object')"


def _in(values) -> str:
    return ",".join("?" * len(values))


def _drop_row(conn: sqlite3.Connection, task_id: str) -> None:
    """删一条摘要，连同带着它的第 ② 层说明里那一行和它的账本行。在调用方的事务里。"""
    conn.execute("DELETE FROM task_summaries WHERE task_id=?", (task_id,))
    drop_from_layer2(conn, "summary", task_id)


def drop_summaries_for_entries(conn: sqlite3.Connection, entry_ids: Iterable[int]) -> int:
    """input_entry_ids 或 source_entry_ids 和这些编号有交集的摘要整行删掉，返回删了几条。
    只要 conn 就能调（备份恢复时没有完整的服务）；Forgetter 在忘掉的那个事务里调，能重复调。"""
    ids = sorted({int(i) for i in entry_ids})
    if not ids:
        return 0
    js = json.dumps(ids)
    with transaction(conn):
        rows = [r[0] for r in conn.execute(
            "SELECT task_id FROM task_summaries s WHERE "
            "EXISTS (SELECT 1 FROM json_each(s.input_entry_ids) a JOIN json_each(?) b ON a.value=b.value) OR "
            "EXISTS (SELECT 1 FROM json_each(s.source_entry_ids) a JOIN json_each(?) b ON a.value=b.value)",
            (js, js))]
        for task_id in rows:
            _drop_row(conn, task_id)
    if rows:
        log_event(log, "summary.dropped", count=len(rows), why="forget")
    return len(rows)


def _one_line(text) -> str:
    return " ".join(str(text or "").split())


class TaskSummaries:
    def __init__(self, conn: sqlite3.Connection, tasks, history, bg,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._conn = conn
        self._tasks = tasks
        self._history = history
        self._bg = bg
        self._clock = clock
        self._lock = asyncio.Lock()
        # 模型输出不合格的任务：到这个时刻以前先跳过（只在内存里；重启后照常再试）
        self._retry_at: dict[str, float] = {}

    # ---- 写 ----

    def _next_task(self) -> str | None:
        now = self._clock()
        self._retry_at = {k: v for k, v in self._retry_at.items() if v > now}
        rows = self._conn.execute(
            f"SELECT t.id FROM tasks t WHERE t.state IN ({_in(_TERMINAL)}) "
            f"AND t.prompt_version NOT IN ({_in(_LEGACY)}) AND t.drawer IN ('work', 'personal') "
            "AND NOT EXISTS (SELECT 1 FROM task_summaries s WHERE s.task_id=t.id) "
            "AND EXISTS (SELECT 1 FROM entries e WHERE e.session_id=t.session_id AND e.deleted=0 "
            f"AND e.kind IN ({_in(_TALK)})) "
            "ORDER BY (SELECT MAX(ev.id) FROM task_events ev WHERE ev.task_id=t.id "
            f"AND ev.to_state IN ({_in(_TERMINAL)})), t.created_at, t.rowid LIMIT ?",
            (*_TERMINAL, *_LEGACY, *map(str, _TALK), *_TERMINAL, len(self._retry_at) + 1)).fetchall()
        return next((r[0] for r in rows if r[0] not in self._retry_at), None)

    def _entry_lines(self, session_id: str) -> list[tuple[int, str]]:
        rows = self._conn.execute(
            f"SELECT id, kind, content FROM entries WHERE session_id=? AND deleted=0 AND kind IN ({_in(_FED)}) "
            f"AND {_NOT_LAYER2} ORDER BY id", (session_id, *map(str, _FED))).fetchall()
        cap = max(SUMMARY_INPUT_CHARS // 2, 1)
        out: list[tuple[int, str]] = []
        for eid, kind, raw in rows:
            c = json.loads(raw)
            kind = EntryKind(kind)
            if kind is EntryKind.USER_MESSAGE:
                who, text = "用户", c.get("text")
            elif kind is EntryKind.MODEL_TEXT:
                who, text = "它", c.get("text")
            elif kind is EntryKind.TOOL_RESULT:
                who, text = f"工具 {_one_line(c.get('name')) or '?'}", _one_line(c.get("output"))
                if len(text) > SUMMARY_TOOL_RESULT_CHARS:
                    text = text[:SUMMARY_TOOL_RESULT_CHARS] + "…"
            else:
                who, text = "系统", c.get("text")
            line = f"#{eid} {who}：{_one_line(text)}"
            if len(line) > cap:
                line = line[:cap] + "…"
            out.append((eid, line))
        return out

    @staticmethod
    def _fit(lines: list[tuple[int, str]]) -> list[tuple[int | None, str]]:
        """全部最多 SUMMARY_INPUT_CHARS 字：超了留头尾、从中间省略并注明。"""
        if sum(len(line) + 1 for _, line in lines) <= SUMMARY_INPUT_CHARS:
            return list(lines)
        half = SUMMARY_INPUT_CHARS // 2
        head: list[tuple[int, str]] = []
        used = 0
        for item in lines:
            if used + len(item[1]) + 1 > half and head:
                break
            head.append(item)
            used += len(item[1]) + 1
        rest = lines[len(head):]
        room = SUMMARY_INPUT_CHARS - used - len(_OMITTED.format(n=len(rest))) - 1
        tail: list[tuple[int, str]] = []
        for item in reversed(rest):
            if len(item[1]) + 1 > room:
                break
            tail.insert(0, item)
            room -= len(item[1]) + 1
        omitted = len(rest) - len(tail)
        return head + ([(None, _OMITTED.format(n=omitted))] if omitted else []) + tail

    async def run_once(self) -> int:
        async with self._lock:
            return await self._run_once()

    async def _run_once(self) -> int:
        task_id = self._next_task()
        if task_id is None:
            return 0
        task = self._tasks.get(task_id)
        fed = self._fit(self._entry_lines(task.session_id))
        input_ids = [eid for eid, _ in fed if eid is not None]
        if not input_ids:
            return 0
        template = load(TEMPLATE_ID)
        system, user = template.render(title=_one_line(task.title), outcome=t(f"task.status.{task.state.value}"),
                                       entries="\n".join(line for _, line in fed))
        try:
            result, _ = await self._bg.complete_json(f"task_summary:{task_id}", template.version, system, user,
                                                     SUMMARY_SCHEMA)
        except (ModelUnavailable, BadModelOutput) as e:
            if isinstance(e, BadModelOutput):
                self._retry_at[task_id] = self._clock() + SUMMARY_RETRY_S
            elif isinstance(e, BgBackoff):      # 这条还要等：先写别的任务的，别让一条卡住后面全部
                self._retry_at[task_id] = self._clock() + e.wait_s
            log_event(log, "summary.skipped", task_id=task_id, error_type=type(e).__name__,
                      cause=getattr(e, "cause", ""))
            return 0
        # 依据编号只认这次真喂给模型的（省略掉的中间、第 ② 层说明、工具调用都不算）；先在 Python 里筛，
        # 模型给的超大整数不会进 SQL
        allowed = set(input_ids)
        cited = [i for i in dict.fromkeys(result["source_entry_ids"]) if i in allowed]
        with transaction(self._conn):
            if self._conn.execute("SELECT 1 FROM task_summaries WHERE task_id=?", (task_id,)).fetchone():
                return 0
            # 删除或改写已提交给模型的历史后，丢弃旧结果，让下一轮重新生成。
            if self._fit(self._entry_lines(task.session_id)) != fed:
                log_event(log, "summary.discarded", task_id=task_id, reason="input_changed")
                return 0
            sources = [i for i in cited
                       if self._conn.execute("SELECT 1 FROM entries WHERE id=? AND session_id=? AND deleted=0",
                                             (i, task.session_id)).fetchone()]
            persona_row = self._conn.execute("SELECT persona_id FROM tasks WHERE id=?", (task_id,)).fetchone()
            persona_id = persona_row[0] if persona_row else DEFAULT_PERSONA
            self._conn.execute(
                "INSERT INTO task_summaries (task_id, drawer, project, schedule_id, done, stopped_at, open_points, "
                "source_entry_ids, input_entry_ids, template_version, created_at, persona_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (task_id, str(task.drawer), task.project, schedule_of(self._conn, task_id), result["done"],
                 result["stopped_at"], result["open_points"], json.dumps(sources), json.dumps(input_ids),
                 template.version, now_iso(), persona_id))
        log_event(log, "summary.written", task_id=task_id, inputs=len(input_ids), sources=len(sources),
                  dropped_sources=len(set(result["source_entry_ids"])) - len(sources))
        return 1

    async def run_forever(self, wakeup: asyncio.Event, poll_s: float = 10.0) -> None:
        while True:
            try:
                while await self.run_once():
                    pass
            except Exception as e:      # CancelledError 不是 Exception，照常往外抛
                log_event(log, "summary.loop_error", error_type=type(e).__name__)
            try:
                await asyncio.wait_for(wakeup.wait(), poll_s)
            except TimeoutError:
                pass
            wakeup.clear()

    # ---- 删 ----

    def drop_for_entries(self, entry_ids: Iterable[int]) -> int:
        return drop_summaries_for_entries(self._conn, entry_ids)

    # ---- 取 ----

    def latest(self, drawer: str, project: str | None = None, schedule_id: str | None = None, *,
               persona: str = DEFAULT_PERSONA) -> dict | None:
        """按条件取最新一条。取的时候复查：依据或喂进去的记录有已经删了的，跳过并顺手删掉（连同第 ② 层那一行）。"""
        where, params = ["s.drawer=?", "s.persona_id=?"], [str(drawer), persona]
        if project is not None:
            where.append("s.project=?")
            params.append(project)
        if schedule_id is not None:
            where.append("s.schedule_id=?")
            params.append(schedule_id)
        with transaction(self._conn):
            rows = self._conn.execute(
                "SELECT s.task_id, t.title, s.done, s.stopped_at, s.open_points, s.input_entry_ids, "
                "s.source_entry_ids, s.created_at, (SELECT MAX(ev.at) FROM task_events ev WHERE ev.task_id=s.task_id "
                f"AND ev.to_state IN ({_in(_TERMINAL)})) FROM task_summaries s JOIN tasks t ON t.id=s.task_id "
                f"WHERE {' AND '.join(where)} ORDER BY s.created_at DESC, s.rowid DESC",
                (*_TERMINAL, *params)).fetchall()
            for task_id, title, done, stopped_at, open_points, inputs, sources, created_at, ended_at in rows:
                ids = sorted(set(json.loads(inputs)) | set(json.loads(sources)))
                gone = ids and self._conn.execute(
                    "SELECT 1 FROM entries WHERE deleted=1 AND id IN (SELECT value FROM json_each(?)) LIMIT 1",
                    (json.dumps(ids),)).fetchone()
                if gone:
                    _drop_row(self._conn, task_id)
                    log_event(log, "summary.dropped", count=1, why="source_gone_on_read", task_id=task_id)
                    continue
                return {"task_id": task_id, "title": title, "date": (ended_at or created_at)[:10], "done": done,
                        "stopped_at": stopped_at, "open_points": open_points}
        return None

    def summary_for(self, scope: Scope, first_text: str) -> tuple[str, str] | None:
        """给 Recall.layer2 用：话里有"接着上次"或者任务有项目才取。返回 (摘要所属任务编号, 一行文字) 或 None。"""
        persona = getattr(scope, "persona", DEFAULT_PERSONA)
        if scope.project:
            got = self.latest(scope.drawer, project=scope.project, persona=persona)
        elif command_search("continue_last", first_text):
            got = self.latest(scope.drawer, persona=persona)
        else:
            return None
        if got is None:
            return None
        return got["task_id"], (f"{got['date']}【{got['title']}】做了：{got['done']}；停在：{got['stopped_at']}；"
                                f"没定的：{got['open_points']}")
