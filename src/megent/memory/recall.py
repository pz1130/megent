"""召回（第 8.5 节）：过滤链、第 ① 层（系统提示里的速写和通用偏好）、第 ② 层（开工时推一次）、
第 ③ 层的三个查询工具。

过滤链：抽屉 → 全文 → 权威状态 → 排序 → 上下文账本 → 截断 → 带来源注入。
抽屉一律来自任务配置（Scope），不来自工具参数。召回记录只记 id、名次和理由码，不记正文。
"""
from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from megent.db import now_iso, transaction
from megent.drawers import visible_drawers, Drawer
from megent.harness.limits import (LAYER1_HABITS, LAYER2_HISTORY, LAYER2_MATERIALS, LAYER2_NOTE_CHARS,
                                   LAYER2_NOTES, LAYER2_RECORDS, LAYER2_TOKENS)
from megent.history.search import HistorySearch, entry_search_text
from megent.history.store import EntryKind, HistoryStore
from megent.i18n import t
from megent.memory.store import SEARCHABLE, MemoryStore, Record, RecordStatus, RecordType, SourceRole
from megent.notes.render import EMPTY_MEMORY_RESULTS, LAYER2_NOTES_HEAD
from megent.personas import DEFAULT_PERSONA, SHARED_BLOCKS
from megent.prompts import builtin, task_version_of
from megent.search.fts import FtsTable
from megent.search.tokenize import build_match, is_single_char_query, normalize

if TYPE_CHECKING:
    from megent.habits.apply import HabitApplier
    from megent.notes.store import Note

RECALL_ITEMS = 5
RECALL_NOTES = 3
RECALL_TOKENS = 1500
RECALL_CALLS_PER_TASK = 30
LAYER1_PREFS = 20
LAYER1_PREF_TOKENS = 1500

_TYPE_LABEL = {"fact": "事实", "preference": "偏好", "decision": "决定", "habit": "习惯"}
_WHO_LABEL = {"user_message": "你", "model_text": "它", "tool_result": "工具", "compaction": "摘要"}


def est_tokens(text: str) -> int:
    return math.ceil(len(text.encode("utf-8")) / 3)


@dataclass(frozen=True)
class Scope:
    task_id: str | None
    drawer: str
    project: str | None = None
    persona: str = DEFAULT_PERSONA
    share_work: bool = False


def scope_for(conn: sqlite3.Connection, task_id: str | None, drawer: str,
              project: str | None = None, persona_id: str = DEFAULT_PERSONA) -> Scope:
    share_work = False
    if persona_id != DEFAULT_PERSONA:
        row = conn.execute("SELECT share_work FROM personas WHERE id=?", (persona_id,)).fetchone()
        share_work = bool(row[0]) if row is not None else False
    return Scope(task_id, drawer, project, persona=persona_id, share_work=share_work)


def _call_with_persona(fn, *args, persona: str):
    try:
        return fn(*args, persona=persona)
    except TypeError:
        return fn(*args)


@dataclass(frozen=True)
class Layer1:
    sketch: str
    prefs: tuple[Record, ...]
    text: str


# 给模型看的（不进翻译文件）；原文在 prompts/builtin.py
from megent.prompts.builtin import HEAD_PREFS, HEAD_SKETCH, LABEL_GUESS, LABEL_HISTORY, LABEL_OTHERS_MATERIAL
from megent.prompts.builtin import HEAD_HABITS as LAYER1_HABITS_HEAD
from megent.prompts.builtin import HEAD_MEMORY as LAYER2_MEMORY_HEAD
from megent.prompts.builtin import HEAD_SUMMARY as LAYER2_SUMMARY_HEAD


def _note_line(note: Note) -> str:
    topic = " ".join(note.topic.splitlines())
    content = " ".join(note.content.splitlines())
    return f"[笔记 {note.id} · {topic}] {content}"


def layer2_text(items: Iterable[dict], prompt_version: str | None = None, *,
                extra_note: str | None = None) -> str:
    """按条目拼第 ② 层的文字：记忆、材料、对话历史、笔记、摘要，有才放，空行隔开；都没有是 ""。
    推的时候和忘掉后重写时都用它，两边的样子一样。"""
    items = list(items)
    mem = [i["line"] for i in items if i["kind"] == "memory"]
    mats = [i["line"] for i in items if i["kind"] == "material"]
    hist = [i["line"] for i in items if i["kind"] == "history"]
    notes = [i["line"] for i in items if i["kind"] == "note"]
    summaries = [i["line"] for i in items if i["kind"] == "summary"]
    parts: list[str] = []
    if mem:
        parts.append(builtin.HEAD_MEMORY + "\n" + "\n".join(f"- {line}" for line in mem))
    if mats:
        parts.append(builtin.HEAD_MATERIALS + "\n" + "\n".join(f"- {line}" for line in mats))
    if hist:
        parts.append(builtin.HEAD_HISTORY + "\n" + "\n".join(f"- {line}" for line in hist))
    if notes:
        parts.append(LAYER2_NOTES_HEAD + "\n" + "\n".join(f"- {line}" for line in notes))
    if summaries:
        parts.append(builtin.HEAD_SUMMARY + "\n" + "\n".join(summaries))
    if extra_note:
        parts.append(extra_note)
    return "\n\n".join(parts)


@dataclass(frozen=True)
class Layer2:
    text: str
    record_ids: tuple[str, ...]
    note_ids: tuple[str, ...]
    summary_task: str | None
    items: tuple[dict, ...] = ()        # [{"kind": "memory"|"material"|"history"|"note"|"summary", "id", "line"}]
    material_ids: tuple[str, ...] = ()
    history_ids: tuple[str, ...] = ()
    extra_note: str | None = None

    def note_content(self) -> dict:
        """记进任务会话的 SYSTEM_NOTE：text 是模型看到的；layer2 留着条目，忘掉某一条时能把它拿掉。"""
        data: dict = {
            "record_ids": list(self.record_ids),
            "note_ids": list(self.note_ids),
            "summary_task": self.summary_task,
            "material_ids": list(self.material_ids),
            "history_ids": list(self.history_ids),
            "items": list(self.items),
        }
        if self.extra_note:
            data["extra_note"] = self.extra_note
        return {"text": self.text, "layer2": data}


_LAYER2_MATCH = {
    "memory": "EXISTS (SELECT 1 FROM json_each(content,'$.layer2.record_ids') WHERE value=?)",
    "note": "EXISTS (SELECT 1 FROM json_each(content,'$.layer2.note_ids') WHERE value=?)",
    "summary": "json_extract(content,'$.layer2.summary_task')=?",
    "material": "EXISTS (SELECT 1 FROM json_each(content,'$.layer2.material_ids') WHERE value=?)",
    "history": "EXISTS (SELECT 1 FROM json_each(content,'$.layer2.history_ids') WHERE value=?)",
}


def drop_from_layer2(conn: sqlite3.Connection, kind: str, object_id: str, *,
                     session_id: str | None = None) -> int:
    """忘掉（或删掉）一条记忆 / 材料 / 历史 / 笔记 / 上次任务摘要时：所有带着它的第 ② 层 SYSTEM_NOTE 拿掉这一条，按剩下的重写
    text（一段全没了这段就不要；全没了 text 是 ""）。在调用方的事务里做；能重复调（第二次找不到就什么都不做）。
    记忆由 Forgetter 的 record_drops 调；笔记、摘要给 Task 23、20 在 entry_drops 里调。返回改了几条。"""
    object_id = str(object_id)
    with transaction(conn):
        rows = conn.execute(
            "SELECT id, session_id, content FROM entries WHERE kind=? AND deleted=0 AND json_type(content,'$.layer2')='object' "
            f"AND {_LAYER2_MATCH[kind]} AND (? IS NULL OR session_id=?)",
            (str(EntryKind.SYSTEM_NOTE), object_id, session_id, session_id)).fetchall()
        for eid, sid, raw in rows:
            content = json.loads(raw)
            l2 = content["layer2"]
            l2["items"] = [i for i in l2.get("items", []) if not (i["kind"] == kind and str(i["id"]) == object_id)]
            if kind == "memory":
                l2["record_ids"] = [r for r in l2.get("record_ids", []) if str(r) != object_id]
            elif kind == "note":
                l2["note_ids"] = [n for n in l2.get("note_ids", []) if str(n) != object_id]
            elif kind == "material":
                l2["material_ids"] = [m for m in l2.get("material_ids", []) if str(m) != object_id]
            elif kind == "history":
                l2["history_ids"] = [h for h in l2.get("history_ids", []) if str(h) != object_id]
            else:
                l2["summary_task"] = None
            trow = conn.execute("SELECT prompt_version FROM tasks WHERE session_id=?", (sid,)).fetchone()
            content["text"] = layer2_text(l2["items"], trow[0] if trow else None,
                                          extra_note=l2.get("extra_note"))
            conn.execute("UPDATE entries SET content=? WHERE id=?", (json.dumps(content, ensure_ascii=False), eid))
        conn.execute(
            "DELETE FROM context_ledger WHERE kind=? AND object_id=? "
            "AND (? IS NULL OR task_id IN (SELECT id FROM tasks WHERE session_id=?))",
            (kind, object_id, session_id, session_id))
    return len(rows)


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


class Recall:
    def __init__(self, conn: sqlite3.Connection, memory: MemoryStore, history_search: HistorySearch,
                 materials, history: HistoryStore,
                 sketch_text: Callable[[str], str] = lambda drawer: "") -> None:
        self._conn = conn
        self._memory = memory
        self._hs = history_search
        self._materials = materials
        self._history = history
        self._sketch_text = sketch_text
        self._fts = FtsTable(conn, "memory_fts", ("body", "terms"))
        self.habits: HabitApplier | None = None
        # 第 ②、③ 层笔记和第 ② 层的上次任务摘要：接线时换成真的（NoteStore.search、
        # Task 20 的 megent.harness.summary.TaskSummaries.summary_for；服务里的接线在 Task 39）
        # notes_for(drawer, queries, limit, max_chars) -> 有 id、topic、content 的笔记列表
        # summary_for(scope, first_text) -> (摘要所属任务编号, 摘要文字) 或 None。只给文字算编程错误（TypeError）：
        #   第 ② 层的摘要条目、账本都按这个任务编号记，忘掉时 drop_from_layer2(conn, "summary", 任务编号) 才找得到
        self.notes_for: Callable[[str, list[str], int, int], list[Note]] = lambda drawer, queries, limit, max_chars: []
        self.summary_for: Callable[[Scope, str], tuple[str, str] | None] = lambda scope, first_text: None
        self.skills: Callable[[str, str | None], str] | None = None

    # ---- 账本、记录、次数 ----

    def calls_left(self, task_id: str) -> int:
        n = self._conn.execute("SELECT count(*) FROM recall_log WHERE task_id=? AND layer='3'",
                               (task_id,)).fetchone()[0]
        return max(0, RECALL_CALLS_PER_TASK - n)

    def _limited(self, scope: Scope) -> bool:
        return scope.task_id is not None and self.calls_left(scope.task_id) <= 0

    def _in_ledger(self, scope: Scope, kind: str, object_id: str) -> bool:
        if scope.task_id is None:
            return False
        return self._conn.execute(
            "SELECT 1 FROM context_ledger WHERE task_id=? AND kind=? AND object_id=?",
            (scope.task_id, kind, str(object_id))).fetchone() is not None

    def _ledger_add(self, scope: Scope, kind: str, ids: Iterable[str]) -> None:
        if scope.task_id is None:
            return
        for i in ids:
            self._conn.execute(
                "INSERT OR IGNORE INTO context_ledger (task_id, kind, object_id, at) VALUES (?,?,?,?)",
                (scope.task_id, kind, str(i), now_iso()))

    def _log(self, task_id: str | None, layer: str, origin: str, hits: list[dict]) -> None:
        self._conn.execute(
            "INSERT INTO recall_log (task_id, layer, origin, hits, at) VALUES (?,?,?,?,?)",
            (task_id, layer, origin, json.dumps(hits, ensure_ascii=False), now_iso()))

    # ---- 过滤链前四步 ----

    def _candidates(self, queries: list[str], drawers: tuple[str, ...], *,
                    persona: str = DEFAULT_PERSONA, share_work: bool = False) -> list[Record]:
        if is_single_char_query(queries):
            seen: dict[str, Record] = {}
            for q in queries:
                ch = normalize(q).strip()
                if not ch:
                    continue
                for rec in self._memory.scan_contains(ch, drawers, SEARCHABLE, personas=[persona]):
                    seen.setdefault(rec.id, rec)
                if share_work and persona != DEFAULT_PERSONA:
                    for rec in self._memory.scan_contains(ch, drawers, SEARCHABLE, personas=[DEFAULT_PERSONA]):
                        if rec.block in SHARED_BLOCKS:
                            seen.setdefault(rec.id, rec)
            return list(seen.values())
        match = build_match(queries)
        if match is None:
            return []
        rows = self._fts.search(match, 50, weights=(1.0, 5.0))
        return self._memory.by_seq([r for r, _ in rows])

    def _filter(self, recs: list[Record], drawers: tuple[str, ...], statuses, since, until,
                project: str | None, *, persona: str = DEFAULT_PERSONA,
                share_work: bool = False) -> tuple[list[Record], list[dict]]:
        today = _today()
        statuses = set(statuses)
        kept: list[Record] = []
        dropped: list[dict] = []
        for rank, rec in enumerate(recs, 1):
            reason = None
            visible_persona = (
                rec.persona_id == persona
                or (share_work and persona != DEFAULT_PERSONA and rec.persona_id == DEFAULT_PERSONA
                    and rec.block in SHARED_BLOCKS)
            )
            if not visible_persona:
                reason = "persona"
            elif rec.status not in statuses:
                reason = "status"
            elif rec.drawer not in drawers:
                reason = "drawer"
            elif rec.valid_to is not None and rec.valid_to[:10] < today:
                reason = "expired"
            elif since is not None and rec.updated_at[:10] < since:
                reason = "date"
            elif until is not None and rec.updated_at[:10] > until:
                reason = "date"
            if reason:
                dropped.append({"id": rec.id, "rank": rank, "stage": "filtered", "reason": reason})
            else:
                kept.append(rec)
        if project:
            kept = sorted(kept, key=lambda r: 0 if r.project == project else 1)   # 稳定排序
        return kept, dropped

    def memory_hits(self, drawer: str, queries: list[str], limit: int = 20,
                    statuses: Iterable[RecordStatus] = SEARCHABLE, *, exclude_habits: bool = False,
                    persona: str = DEFAULT_PERSONA, share_work: bool = False) -> list[Record]:
        drawers = visible_drawers(Drawer.parse(drawer)) if drawer in ("work", "bank", "personal") else (drawer,)
        recs = self._candidates(queries, drawers, persona=persona, share_work=share_work)
        kept, _ = self._filter(recs, drawers, statuses, None, None, None, persona=persona, share_work=share_work)
        if exclude_habits:
            kept = [r for r in kept if r.type is not RecordType.HABIT]
        return kept[:limit]

    # ---- 注入的样子 ----

    def _source_label(self, rec: Record) -> str:
        parts: list[str] = []
        for s in rec.sources:
            if s.kind == "entry":
                r = self._conn.execute("SELECT created_at FROM entries WHERE id=?", (s.entry_id,)).fetchone()
                day = r[0][:10] if r else ""
                who = "你认可的" if s.role is SourceRole.AGENT_CONFIRMED else "你在对话里说的"
                label = f"{who}，{day}" if day else who
            else:
                path = self._materials.rel_path(s.material_id) if s.material_id else None
                label = f"材料：{path or '?'}"
            if label not in parts:
                parts.append(label)
        return " / ".join(parts)

    def _memory_line(self, rec: Record, prompt_version: str | None = None, *,
                     scope_persona: str = DEFAULT_PERSONA) -> str:
        head = f"[记忆 {rec.id} · {_TYPE_LABEL.get(str(rec.type), str(rec.type))} · {t(f'drawer.{rec.drawer}')}]"
        body = rec.content
        if rec.status is RecordStatus.GUESS:
            body += builtin.LABEL_GUESS
        elif rec.status is RecordStatus.DISPUTED:
            body += "（有争议）"
        if rec.context:
            body += f"（场合：{rec.context}）"
        if scope_persona != DEFAULT_PERSONA and rec.persona_id == DEFAULT_PERSONA:
            body += builtin.LABEL_SHARED
        src = self._source_label(rec)
        return f"{head} {body}" + (f"〔来源：{src}〕" if src else "")

    # ---- 第 ③ 层：查记忆 ----

    def search_memory(self, scope: Scope, queries: list[str], since: str | None = None,
                      until: str | None = None) -> str:
        return self.search_memory_with_notes(scope, queries, since, until)[0]

    def search_memory_with_notes(self, scope: Scope, queries: list[str], since: str | None,
                                 until: str | None) -> tuple[str, list[str]]:
        if self._limited(scope):
            return f"本任务的查询次数已用完（{RECALL_CALLS_PER_TASK} 次）。", []
        pv = task_version_of(self._conn, scope.task_id)
        drawers = visible_drawers(Drawer.parse(scope.drawer))
        recs = self._candidates(queries, drawers, persona=scope.persona, share_work=scope.share_work)
        if self.habits is not None:
            recs = [rec for rec in recs if rec.type is not RecordType.HABIT]
        kept, hits = self._filter(recs, drawers, SEARCHABLE, since, until, scope.project,
                                  persona=scope.persona, share_work=scope.share_work)
        lines: list[str] = []
        injected: list[str] = []
        used = 0
        left = 0
        rank_of = {r.id: i for i, r in enumerate(recs, 1)}
        for rec in kept:
            rank = rank_of.get(rec.id, 0)
            if self._in_ledger(scope, "memory", rec.id):
                lines.append(f"记忆 #{rec.id} 已在上文")
                hits.append({"id": rec.id, "rank": rank, "stage": "in_context", "reason": "ok"})
                continue
            line = self._memory_line(rec, pv, scope_persona=scope.persona)
            cost = est_tokens(line)
            if len(injected) >= RECALL_ITEMS or used + cost > RECALL_TOKENS:
                left += 1
                hits.append({"id": rec.id, "rank": rank, "stage": "budget", "reason": "budget"})
                continue
            lines.append(line)
            injected.append(rec.id)
            used += cost
            hits.append({"id": rec.id, "rank": rank, "stage": "injected", "reason": "ok"})
        if left:
            lines.append(f"（还有 {left} 条没放下，换个说法、或加日期范围再查）")
        hits.sort(key=lambda h: h["rank"])
        with transaction(self._conn):
            note_ids = self._append_notes(scope, queries, lines, hits)
            self._ledger_add(scope, "memory", injected)
            self._log(scope.task_id, "3", "SearchMemory", hits)
        return "\n".join(lines) if lines else EMPTY_MEMORY_RESULTS, note_ids

    def _append_notes(self, scope: Scope, queries: list[str], lines: list[str], hits: list[dict]) -> list[str]:
        text = "\n".join([*lines, LAYER2_NOTES_HEAD])
        tokens_left = RECALL_TOKENS - est_tokens(text)
        if tokens_left <= 0:
            return []
        note_lines: list[str] = []
        injected: list[str] = []
        found_notes = _call_with_persona(
            self.notes_for, scope.drawer, queries, RECALL_NOTES, tokens_left * 3, persona=scope.persona
        )
        for rank, note in enumerate(found_notes, 1):
            line = f"- {_note_line(note)}"
            cost = est_tokens("\n" + line)
            stage = "budget"
            if cost <= tokens_left:
                tokens_left -= cost
                note_lines.append(line)
                injected.append(note.id)
                stage = "injected"
            hits.append({"id": note.id, "kind": "note", "rank": rank, "stage": stage,
                         "reason": "ok" if stage == "injected" else "budget"})
        if note_lines:
            lines.extend([LAYER2_NOTES_HEAD, *note_lines])
            self._ledger_add(scope, "note", injected)
        return injected

    # ---- 第 ③ 层：查历史 ----

    def _history_line(self, entry_id: int, kind: str, created_at: str, text: str,
                      prompt_version: str | None = None) -> str:
        who = _WHO_LABEL.get(kind, kind)
        return f"[历史 #{entry_id} · {created_at[:10]} · {who}] {text} —— {builtin.LABEL_HISTORY}"

    def search_history(self, scope: Scope, queries: list[str], since: str | None = None,
                       until: str | None = None) -> str:
        if self._limited(scope):
            return f"本任务的查询次数已用完（{RECALL_CALLS_PER_TASK} 次）。"
        if is_single_char_query(queries):
            with transaction(self._conn):
                self._log(scope.task_id, "3", "SearchHistory", [])
            return "没有找到（对话历史不支持单个字的查询）"
        pv = task_version_of(self._conn, scope.task_id)
        found = self._hs.search(queries, scope.drawer, since=since, until=until, persona=scope.persona)
        lines, hits, injected, used, left = [], [], [], 0, 0
        for rank, h in enumerate(found, 1):
            if self._in_ledger(scope, "history", str(h.entry_id)):
                lines.append(f"历史 #{h.entry_id} 已在上文")
                hits.append({"id": h.entry_id, "rank": rank, "stage": "in_context", "reason": "ok"})
                continue
            line = self._history_line(h.entry_id, h.kind, h.created_at, h.text, pv)
            cost = est_tokens(line)
            if len(injected) >= RECALL_ITEMS or used + cost > RECALL_TOKENS:
                left += 1
                hits.append({"id": h.entry_id, "rank": rank, "stage": "budget", "reason": "budget"})
                continue
            lines.append(line)
            injected.append(str(h.entry_id))
            used += cost
            hits.append({"id": h.entry_id, "rank": rank, "stage": "injected", "reason": "ok"})
        if left:
            lines.append(f"（还有 {left} 条没放下，换个说法、或加日期范围再查）")
        if not lines:
            lines.append("没有找到相关的对话。")
        with transaction(self._conn):
            self._ledger_add(scope, "history", injected)
            self._log(scope.task_id, "3", "SearchHistory", hits)
        return "\n".join(lines)

    def fetch_history(self, scope: Scope, entry_id: int, before: int = 0, after: int = 0, offset: int = 0) -> str:
        if self._limited(scope):
            return f"本任务的查询次数已用完（{RECALL_CALLS_PER_TASK} 次）。"
        drawer = self._hs.entry_drawer(entry_id)
        persona = self._hs.entry_persona(entry_id)
        if drawer is None or drawer != scope.drawer or persona != scope.persona:
            reason = "persona" if (drawer == scope.drawer and persona != scope.persona) else "drawer"
            with transaction(self._conn):
                self._log(scope.task_id, "3", "FetchHistory",
                          [{"id": entry_id, "rank": 1, "stage": "filtered", "reason": reason}])
            return "记录编号无效"
        if self._history.get(entry_id).deleted:
            with transaction(self._conn):
                self._log(scope.task_id, "3", "FetchHistory",
                          [{"id": entry_id, "rank": 1, "stage": "filtered", "reason": "deleted"}])
            return f"#{entry_id} 已删除"
        pv = task_version_of(self._conn, scope.task_id)
        entries = self._hs.neighbours(entry_id, before, after)
        lines, hits, injected, used = [], [], [], 0
        continuation = None
        for rank, e in enumerate(entries, 1):
            text = entry_search_text(e)
            if text is None:
                continue
            start = offset if e.id == entry_id else 0
            line = self._history_line(e.id, str(e.kind), e.created_at, text[start:], pv)
            cost = est_tokens(line)
            more_after = len(entries) - rank
            hint = f"（接着取：entry_id={e.id}, offset={start}, after={more_after}）"
            reserve = est_tokens(hint) + 8
            if used + cost > RECALL_TOKENS - reserve:
                continuation = hint
                if not injected:
                    frame = self._history_line(e.id, str(e.kind), e.created_at, "", pv)
                    budget = (RECALL_TOKENS - reserve - est_tokens(frame)) * 3
                    part = text[start:].encode("utf-8")[:budget].decode("utf-8", errors="ignore")
                    lines.append(self._history_line(e.id, str(e.kind), e.created_at, part, pv))
                    hits.append({"id": e.id, "rank": rank, "stage": "injected", "reason": "partial"})
                    continuation = f"（接着取：entry_id={e.id}, offset={start + len(part)}, after={more_after}）"
                break
            lines.append(line)
            injected.append(str(e.id))
            used += cost + 1
            hits.append({"id": e.id, "rank": rank, "stage": "injected", "reason": "ok"})
        if continuation is not None:
            lines.append(continuation)
        with transaction(self._conn):
            self._ledger_add(scope, "history", injected)
            self._log(scope.task_id, "3", "FetchHistory", hits)
        return "\n".join(lines) if lines else f"#{entry_id} 没有可显示的内容"

    # ---- 第 ③ 层：查材料 ----

    def _material_line(self, h) -> str:
        oid = f"c{h.chunk_id}"
        who = "用户写的" if h.author == "user" else "别人写的"
        line = f"[材料 {oid} · {h.rel_path} · {h.loc} · {who}] {h.text}"
        if h.author != "user":
            line += builtin.LABEL_OTHERS_MATERIAL
        return line

    def search_materials(self, scope: Scope, queries: list[str]) -> str:
        if self._limited(scope):
            return f"本任务的查询次数已用完（{RECALL_CALLS_PER_TASK} 次）。"
        pv = task_version_of(self._conn, scope.task_id)
        found = self._materials.search(queries, scope.drawer, limit=20, persona=scope.persona)
        lines, hits, injected, used, left = [], [], [], 0, 0
        for rank, h in enumerate(found, 1):
            oid = f"c{h.chunk_id}"
            if self._in_ledger(scope, "material", oid):
                lines.append(f"材料 {oid} 已在上文")
                hits.append({"id": oid, "rank": rank, "stage": "in_context", "reason": "ok"})
                continue
            line = self._material_line(h)
            cost = est_tokens(line)
            if len(injected) >= RECALL_ITEMS or used + cost > RECALL_TOKENS:
                left += 1
                hits.append({"id": oid, "rank": rank, "stage": "budget", "reason": "budget"})
                continue
            lines.append(line)
            injected.append(oid)
            used += cost
            hits.append({"id": oid, "rank": rank, "stage": "injected", "reason": "ok"})
        if left:
            lines.append(f"（还有 {left} 条没放下，换个说法再查）")
        if not lines:
            lines.append("没有找到相关的材料。")
        with transaction(self._conn):
            self._ledger_add(scope, "material", injected)
            self._log(scope.task_id, "3", "SearchMaterials", hits)
        return "\n".join(lines)

    # ---- 第 ① 层 ----

    def _layer1_prefs(self, persona: str = DEFAULT_PERSONA) -> list[Record]:
        """第 ① 层放进系统提示的通用偏好（第 ② 层据此不再重复推）。"""
        prefs: list[Record] = []
        used = 0
        for rec in self._memory.find(drawers=["both"], statuses=[RecordStatus.ACTIVE], personas=[persona]):
            if rec.type is not RecordType.PREFERENCE or rec.tag == "principle":
                continue
            line = f"- {rec.content}"
            cost = est_tokens(line)
            if len(prefs) >= LAYER1_PREFS or used + cost > LAYER1_PREF_TOKENS:
                break
            prefs.append(rec)
            used += cost
        return prefs

    def layer1(self, scope: Scope, prompt_version: str | None = None) -> Layer1:
        sketch = _call_with_persona(self._sketch_text, scope.drawer, persona=scope.persona) or ""
        prefs = self._layer1_prefs(scope.persona)
        parts: list[str] = []
        if sketch.strip():
            parts.append(builtin.HEAD_SKETCH + "\n" + sketch.strip())
        if prefs:
            parts.append(builtin.HEAD_PREFS + "\n" + "\n".join(f"- {r.content}" for r in prefs))
        habits = []
        if self.habits is not None and scope.task_id is not None:
            habits = self.habits.matching(scope.task_id, scope.drawer, persona=scope.persona)[:LAYER1_HABITS]
            if habits:
                parts.append(builtin.HEAD_HABITS + "\n" + "\n".join(
                    f"- [{r.context or self.habits.context(r.id)}] {r.content}" for r in habits))
        if self.skills is not None and (skills_text := self.skills(scope.drawer, prompt_version)):
            parts.append(skills_text)
        text = "\n\n".join(parts)
        with transaction(self._conn):
            if habits and self.habits is not None:
                self.habits.mark_used(scope.task_id, [r.id for r in habits])
            self._ledger_add(scope, "memory", [r.id for r in prefs])   # 在系统提示里：第 ②、③ 层不再重复给
            self._log(scope.task_id, "1", "system_prompt",
                      [{"id": r.id, "rank": i, "stage": "injected", "reason": "ok"}
                       for i, r in enumerate([*prefs, *habits], 1)])
        return Layer1(sketch, tuple(prefs), text)

    # ---- 第 ② 层：开工时推一次 ----

    @staticmethod
    def layer2_queries(first_text: str, file_names: Iterable[str], extra_terms: Iterable[str] = ()) -> list[str]:
        """按固定规则拼，不调模型：原话一句；附件文件名（去掉扩展名）和额外的词用空格连成另一句（有才加）。"""
        words = [Path(n).stem for n in file_names] + list(extra_terms)
        extra = " ".join(w.strip() for w in words if w and w.strip())
        return [first_text] + ([extra] if extra else [])

    def layer2(self, scope: Scope, first_text: str, file_names: list[str],
               extra_terms: Iterable[str] = (), *, force: bool = False,
               extra_note: str | None = None) -> Layer2:
        """任务开工时推一次。写账本和 recall_log 用 transaction：调用方开了事务就并进去（Task 19）。"""
        pv = task_version_of(self._conn, scope.task_id)
        queries = self.layer2_queries(first_text, file_names, extra_terms)
        # 记忆：本抽屉加"两边都管"；已经在账本里的、第 ① 层已放进系统提示的不再放
        in_prompt = {r.id for r in self._layer1_prefs(scope.persona)}
        hits: list[dict] = []
        items: list[dict] = []
        injected: list[str] = []
        injected_materials: list[str] = []
        injected_history: list[str] = []
        used = 0
        matches = self.memory_hits(scope.drawer, queries, limit=LAYER2_RECORDS,
                                   exclude_habits=self.habits is not None,
                                   persona=scope.persona, share_work=scope.share_work)
        for rank, rec in enumerate(matches, 1):
            if rec.id in in_prompt or self._in_ledger(scope, "memory", rec.id):
                hits.append({"id": rec.id, "rank": rank, "stage": "in_context", "reason": "ok"})
                continue
            line = self._memory_line(rec, pv, scope_persona=scope.persona)
            cost = est_tokens(f"- {line}")
            if used + cost > LAYER2_TOKENS:
                hits.append({"id": rec.id, "rank": rank, "stage": "budget", "reason": "budget"})
                continue
            items.append({"kind": "memory", "id": rec.id, "line": line})
            injected.append(rec.id)
            used += cost
            hits.append({"id": rec.id, "rank": rank, "stage": "injected", "reason": "ok"})
        # 记忆搜索"强制"：用同一组查询句再搜资料和聊天记录，各取前 3 条，共用 LAYER2_TOKENS 上限（先保记忆，再资料，再聊天记录）
        if force:
            if self._materials is not None:
                mat_found = self._materials.search(queries, scope.drawer, limit=20, persona=scope.persona)
                for rank, h in enumerate(mat_found, 1):
                    if len(injected_materials) >= LAYER2_MATERIALS:
                        break
                    oid = f"c{h.chunk_id}"
                    if self._in_ledger(scope, "material", oid):
                        hits.append({"id": oid, "kind": "material", "rank": rank, "stage": "in_context", "reason": "ok"})
                        continue
                    line = self._material_line(h)
                    cost = est_tokens(f"- {line}")
                    if used + cost > LAYER2_TOKENS:
                        hits.append({"id": oid, "kind": "material", "rank": rank, "stage": "budget", "reason": "budget"})
                        continue
                    items.append({"kind": "material", "id": oid, "line": line})
                    injected_materials.append(oid)
                    used += cost
                    hits.append({"id": oid, "kind": "material", "rank": rank, "stage": "injected", "reason": "ok"})
            if self._hs is not None and not is_single_char_query(queries):
                hist_found = self._hs.search(queries, scope.drawer, limit=20, persona=scope.persona)
                for rank, h in enumerate(hist_found, 1):
                    if len(injected_history) >= LAYER2_HISTORY:
                        break
                    if scope.task_id is not None and h.task_id == scope.task_id:
                        continue
                    hid = str(h.entry_id)
                    if self._in_ledger(scope, "history", hid):
                        hits.append({"id": h.entry_id, "kind": "history", "rank": rank, "stage": "in_context", "reason": "ok"})
                        continue
                    line = self._history_line(h.entry_id, h.kind, h.created_at, h.text, pv)
                    cost = est_tokens(f"- {line}")
                    if used + cost > LAYER2_TOKENS:
                        hits.append({"id": h.entry_id, "kind": "history", "rank": rank, "stage": "budget", "reason": "budget"})
                        continue
                    items.append({"kind": "history", "id": hid, "line": line})
                    injected_history.append(hid)
                    used += cost
                    hits.append({"id": h.entry_id, "kind": "history", "rank": rank, "stage": "injected", "reason": "ok"})
        # 笔记、上次任务摘要
        notes = list(_call_with_persona(
            self.notes_for, scope.drawer, queries, LAYER2_NOTES, LAYER2_NOTE_CHARS, persona=scope.persona
        ) or [])
        items += [{"kind": "note", "id": str(n.id), "line": _note_line(n)} for n in notes]
        got = self.summary_for(scope, first_text)
        if got is not None and not (isinstance(got, tuple) and len(got) == 2):
            raise TypeError("summary_for must return (task_id, text) or None")
        summary_task, summary = (str(got[0]), got[1]) if got is not None and got[1] else (None, None)
        if summary_task is not None:
            items.append({"kind": "summary", "id": summary_task, "line": summary})
        with transaction(self._conn):
            self._ledger_add(scope, "memory", injected)
            self._ledger_add(scope, "material", injected_materials)
            self._ledger_add(scope, "history", injected_history)
            self._ledger_add(scope, "note", [str(n.id) for n in notes])
            if summary_task is not None:
                self._ledger_add(scope, "summary", [summary_task])
            self._log(scope.task_id, "2", "task_start", hits)
        return Layer2(
            layer2_text(items, pv, extra_note=extra_note),
            tuple(injected),
            tuple(str(n.id) for n in notes),
            summary_task,
            tuple(items),
            tuple(injected_materials),
            tuple(injected_history),
            extra_note,
        )

    def layer2_done(self, task_id: str) -> bool:
        """开工记忆推过了没有：不管当时推没推出东西，都记了一行。"""
        return self._conn.execute(
            "SELECT 1 FROM recall_log WHERE task_id=? AND layer='2' AND origin='task_start' LIMIT 1",
            (task_id,)).fetchone() is not None
