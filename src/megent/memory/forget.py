"""忘掉（第 8.11 节；第 5.7 节；附录 B no_relearn、pending_forgets、learn_switches、forget_epoch）。

forget：先把这一行写进忘掉清单（只有编号和来源位置，没有内容），再在一个事务里做完库里的事
（_apply），提交后删文件、通知速写和考题。reapply 逐行读清单，对每一行调同一个 _apply：
从快照恢复以后，标记、删除和共用来源的连带处理都会重做。_apply 每一步先看现状再动手，
重复执行没有副作用。
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from megent.db import now_iso, transaction
from megent.history.store import HistoryStore
from megent.logs import log_event
from megent.materials.store import MaterialStore, span_hash
from megent.memory.asklist import AskList
from megent.memory.extract import InputItem, items_from_chunks, items_from_entries, new_job_id
from megent.memory.store import SEARCHABLE, MemoryStore, RecordStatus, SourceRole
from megent.memory.worker import UNDO_CARD
from megent.outbox import Notifier, OutgoingKind
from megent.paths import Paths

log = logging.getLogger("megent.memory.forget")

SCRUBBED = {"text_key": "memory.scrubbed", "params": {}}
_RECORD_KINDS = ("record", "record_and_source")
# 来源被删时：这些状态改成 DISABLED 并建 rebuild 作业；SUPERSEDED 只停用（不重建，免得和取代它的那条重复）
_REBUILD_FROM = SEARCHABLE | {RecordStatus.REVIEW}


def scrub_outgoing_message(conn: sqlite3.Connection, oid: int) -> None:
    """Clear a forgotten message and any cached copy prepared for sending."""
    body = json.dumps(SCRUBBED, ensure_ascii=False)
    conn.execute("UPDATE outgoing SET kind=?, body=CASE WHEN json_type(body,'$.op_ref')='text' "
                 "THEN json_set(?,'$.op_ref',json_extract(body,'$.op_ref')) ELSE ? END WHERE id=?",
                 (str(OutgoingKind.TEXT), body, body, oid))
    conn.execute("UPDATE outbox SET status=CASE WHEN status='pending' THEN 'void' ELSE status END, "
                 "void_reason=CASE WHEN status='pending' THEN 'forgotten' ELSE void_reason END, "
                 "sent_payload=NULL WHERE outgoing_id=?", (oid,))


class ForgetList:
    """<数据目录>/forget-list.jsonl：只追加，每行写完 flush + fsync；不在快照里（附录 H）。"""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)

    def append(self, entry: dict) -> None:
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
        created = not self._path.exists()
        fd = os.open(self._path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        if created:                      # 新建的文件：目录项也落盘
            dfd = os.open(self._path.parent, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)

    def read(self) -> list[dict]:
        if not self._path.exists():
            return []
        out: list[dict] = []
        for no, raw in enumerate(self._path.read_text(encoding="utf-8").splitlines(), 1):
            if not raw.strip():
                continue
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:  # 写到一半崩溃的最后一行
                log_event(log, "forget_list.bad_line", line_no=no)
                continue
            if isinstance(entry, dict):
                out.append(entry)
        return out


@dataclass(frozen=True)
class ForgetReport:
    records: tuple[str, ...]
    entries: tuple[int, ...]
    materials: tuple[str, ...]
    disabled: tuple[str, ...]


@dataclass
class _After:
    """_apply 留给提交之后做的事。"""
    disabled: list[str] = field(default_factory=list)
    export_files: list[str] = field(default_factory=list)
    deleted_materials: list[str] = field(default_factory=list)
    paused: list[str] = field(default_factory=list)


class Forgetter:
    def __init__(self, conn: sqlite3.Connection, memory: MemoryStore, history: HistoryStore,
                 materials: MaterialStore, paths: Paths, forget_list: ForgetList, asklist: AskList,
                 sketch_drop: Callable[[str], int] = lambda rid: 0,
                 exam_drop: Callable[[str], None] = lambda material_id: None,
                 exam_drop_record: Callable[[str], None] = lambda record_id: None) -> None:
        self._conn = conn
        self._memory = memory
        self._history = history
        self._materials = materials
        self._paths = paths
        self._list = forget_list
        self._asklist = asklist
        self._sketch_drop = sketch_drop
        self._exam_drop = exam_drop
        self._exam_drop_record = exam_drop_record
        # 阶段 2 的联动（Task 17 的 forget_stage2.stage2_drops 造好以后赋上）：都在 _apply 的同一个事务里调，
        # 每个回调都要能重复调（reapply 会再调一遍）
        self.entry_drops: list[Callable[[list[int]], None]] = []   # "连同出处"删完对话记录后，清理摘要、笔记等派生数据
        self.any_drops: list[Callable[[], None]] = []              # 每一行忘掉（记录类）调一次
        self.record_drops: list[Callable[[str], None]] = []        # 每条被忘掉（或派生自它而停用）的记录编号

    # ---- 忘掉 ----

    def forget(self, record_id: str, *, with_source: bool, via: str) -> ForgetReport:
        report, paused = self._forget(record_id, with_source, via)
        for mid in paused:              # 直接调的没有 notifier：只记日志
            log_event(log, "material.relearn_paused", material_id=mid)
        return report

    def _forget(self, record_id: str, with_source: bool, via: str) -> tuple[ForgetReport, list[str]]:
        line = self._line_for(record_id, with_source)
        after = _After()
        with transaction(self._conn):
            n = self._apply(line, after)
        self._after_commit(line, after, delete_all_originals=True)
        log_event(log, "memory.forget", record_id=record_id, via=via, with_source=with_source, changes=n,
                  disabled=len(after.disabled), paused=len(after.paused))
        report = ForgetReport(records=(record_id,), entries=tuple(line.get("entries", [])),
                              materials=tuple(m["id"] for m in line.get("materials", [])),
                              disabled=tuple(after.disabled))
        return report, after.paused

    def request(self, record_id: str, *, with_source: bool, via: str, n: str | None) -> int:
        with transaction(self._conn):
            cur = self._conn.execute(
                "INSERT INTO pending_forgets (record_id, with_source, via, n, created_at) VALUES (?,?,?,?,?)",
                (record_id, int(with_source), via, n, now_iso()))
        return cur.lastrowid

    async def run_pending(self, notifier: Notifier | None = None, *, strict: bool = False) -> int:
        rows = self._conn.execute(
            "SELECT id, record_id, with_source, via, n FROM pending_forgets WHERE done_at IS NULL ORDER BY id"
        ).fetchall()
        done = 0
        for pid, record_id, with_source, via, n in rows:
            paused: list[str] | None
            try:
                _, paused = self._forget(record_id, bool(with_source), via)
            except KeyError:            # 没有这条记录：没什么可忘的，置 done，不回话
                log_event(log, "memory.forget_unknown", pending_id=pid, record_id=record_id)
                paused = None
            except Exception as e:      # 留着，下次启动再做
                log_event(log, "memory.forget_failed", pending_id=pid, error_type=type(e).__name__)
                if strict:
                    raise
                continue
            oids: list[int] = []
            with transaction(self._conn):
                cur = self._conn.execute("UPDATE pending_forgets SET done_at=? WHERE id=? AND done_at IS NULL",
                                         (now_iso(), pid))
                if notifier is not None and cur.rowcount and paused is not None:
                    if n is not None:
                        oids.append(notifier.enqueue(None, OutgoingKind.TEXT,
                                                     {"text_key": "memory.forgot", "params": {"n": n}}))
                    oids += self._enqueue_paused(notifier, paused)
            if notifier is not None:
                for oid in oids:
                    await notifier.announce(oid)
            done += 1
        return done

    def _enqueue_paused(self, notifier: Notifier, paused: list[str]) -> list[int]:
        oids = []
        for mid in paused:
            rel = self._materials.rel_path(mid) or ""
            oids.append(notifier.enqueue(None, OutgoingKind.TEXT,
                                         {"text_key": "material.relearn_paused",
                                          "params": {"name": Path(rel).name}}))
        return oids

    # ---- 学习开关 ----

    def stop_learning_material(self, material_id: str) -> None:
        mat = self._materials.get(material_id)
        line = {"at": now_iso(), "kind": "material_switch", "key": mat.fingerprint,
                "materials": [{"id": mat.id, "fingerprint": mat.fingerprint, "rel_path": mat.rel_path}]}
        self._list.append(line)
        after = _After()
        with transaction(self._conn):
            self._apply(line, after)
        for mid in after.paused:
            log_event(log, "material.relearn_paused", material_id=mid)

    def stop_learning_folder(self, folder: str) -> None:
        folder = folder.strip()
        if not folder or folder.startswith("/") or ".." in Path(folder).parts:
            raise ValueError("folder must be relative to the import directory")
        if not folder.endswith("/"):
            folder += "/"
        line = {"at": now_iso(), "kind": "folder_switch", "key": folder}
        self._list.append(line)
        with transaction(self._conn):
            self._apply(line, _After())

    # ---- 重建（混合来源）----

    def rebuild_items(self, record_id: str) -> tuple[list[InputItem], str] | None:
        try:
            rec = self._memory.get(record_id)
        except KeyError:
            return None
        entry_items: dict[str, tuple[int, InputItem]] = {}
        material_items: dict[str, InputItem] = {}
        for s in rec.sources:
            if s.kind == "entry":
                ids = [s.entry_id]
                if s.role is SourceRole.AGENT_CONFIRMED:
                    if s.confirm_entry_id is None:
                        continue
                    ids.append(s.confirm_entry_id)
                entries = [self._live_entry(i) for i in sorted(set(ids))]
                if any(e is None for e in entries):     # 两条里有一条已删：这个来源不算
                    continue
                for it in items_from_entries(entries):
                    entry_items.setdefault(it.ref, (int(it.ref[1:]), it))
            else:
                ch = self._materials.chunk(s.chunk_id) if s.chunk_id is not None else None
                if ch is None or ch.material_id != s.material_id:
                    continue
                mat = self._materials.get(ch.material_id)
                if mat.status != "active":
                    continue
                for it in items_from_chunks(mat, [ch]):
                    material_items.setdefault(it.ref, it)
        items = [it for _, it in sorted(entry_items.values(), key=lambda x: x[0])] + list(material_items.values())
        if not items:
            return None
        return items, rec.drawer

    def _live_entry(self, entry_id: int | None):
        if entry_id is None:
            return None
        try:
            e = self._history.get(entry_id)
        except KeyError:
            return None
        return None if e.deleted else e

    # ---- 恢复后重做 ----

    def reapply(self) -> int:
        total = 0
        for line in self._list.read():
            after = _After()
            with transaction(self._conn):
                n = self._apply(line, after)
            self._after_commit(line, after, delete_all_originals=False)
            for mid in after.paused:
                log_event(log, "material.relearn_paused", material_id=mid)
            total += n
        if total:
            log_event(log, "memory.forget_reapplied", changes=total)
        return total

    def cleanup_exports(self) -> None:
        if self._has_table("forgotten_exports"):
            for (path,) in self._conn.execute("SELECT path FROM forgotten_exports").fetchall():
                self._unlink_inside(Path(path), self._paths.exports_dir)

    # ---- 清单的一行 ----

    def _line_for(self, record_id: str, with_source: bool) -> dict:
        """拼这次忘掉的那一行并追加进清单。已经忘掉过的：沿用上一行（来源已随 erase 删掉，标记只在清单里）。"""
        rec = self._memory.get(record_id)          # 没有这条记录：KeyError
        kind = "record_and_source" if with_source else "record"
        if rec.status is RecordStatus.DELETED:
            prev = self._last_line(record_id)
            if prev is not None and (prev["kind"] == "record_and_source" or kind == "record"):
                return prev
            marks = prev.get("marks", []) if prev is not None else []
            line = {"at": now_iso(), "kind": kind, "record_id": record_id, "marks": marks}
            if with_source:
                line["entries"] = self._entries_of_marks(marks)
                line["materials"] = self._materials_of_marks(marks)
            self._list.append(line)
            return line
        marks: list[dict] = []
        entries: list[int] = []
        mats: dict[str, dict] = {}
        for s in rec.sources:
            if s.kind == "entry":
                m = {"kind": "entry", "entry_id": s.entry_id, "char_start": s.char_start, "char_end": s.char_end}
                if s.confirm_entry_id is not None:
                    m["confirm_entry_id"] = s.confirm_entry_id
                marks.append(m)
                for eid in (s.entry_id, s.confirm_entry_id):
                    if eid is not None and eid not in entries:
                        entries.append(eid)
            else:
                text_hash = text_len = None
                ch = self._materials.chunk(s.chunk_id) if s.chunk_id is not None else None
                if ch is not None and ch.material_id == s.material_id:
                    th, tl = span_hash(ch.text[s.char_start:s.char_end])
                    if tl > 0:
                        text_hash, text_len = th, tl
                fp = s.fingerprint
                rel_path = None
                if s.material_id is not None:
                    rel_path = self._materials.rel_path(s.material_id)
                    if fp is None and rel_path is not None:
                        fp = self._materials.get(s.material_id).fingerprint
                marks.append({"kind": "material", "fingerprint": fp, "chunk_loc": s.chunk_loc,
                              "char_start": s.char_start, "char_end": s.char_end, "rel_path": rel_path,
                              "text_hash": text_hash, "text_len": text_len})
                if s.material_id is not None and rel_path is not None and s.material_id not in mats:
                    mats[s.material_id] = {"id": s.material_id,
                                           "fingerprint": self._materials.get(s.material_id).fingerprint,
                                           "rel_path": rel_path,
                                           "chunk_ids": [chunk.id for chunk in self._materials.chunks(s.material_id)]}
        line = {"at": now_iso(), "kind": kind, "record_id": record_id, "marks": marks}
        if with_source:
            line["entries"] = entries
            line["materials"] = list(mats.values())
        self._list.append(line)
        return line

    def _last_line(self, record_id: str) -> dict | None:
        found = None
        for line in self._list.read():
            if line.get("kind") in _RECORD_KINDS and line.get("record_id") == record_id:
                found = line
        return found

    @staticmethod
    def _entries_of_marks(marks: list[dict]) -> list[int]:
        out: list[int] = []
        for m in marks:
            if m.get("kind") == "entry":
                for eid in (m.get("entry_id"), m.get("confirm_entry_id")):
                    if eid is not None and eid not in out:
                        out.append(eid)
        return out

    def _materials_of_marks(self, marks: list[dict]) -> list[dict]:
        out: dict[str, dict] = {}
        for m in marks:
            if m.get("kind") != "material" or not m.get("fingerprint") or not m.get("rel_path"):
                continue
            for (mid,) in self._conn.execute("SELECT id FROM materials WHERE fingerprint=? AND rel_path=?",
                                             (m["fingerprint"], m["rel_path"])):
                out.setdefault(mid, {"id": mid, "fingerprint": m["fingerprint"], "rel_path": m["rel_path"]})
        return list(out.values())

    # ---- 库里的事（第一次忘掉和恢复后重做共用）----

    def _apply(self, entry: dict, after: _After) -> int:
        """在调用方的事务里，按清单的一行把库里的事做到位。返回补做了几处。"""
        kind = entry.get("kind")
        if kind in ("material_switch", "folder_switch"):
            return self._apply_switch(entry, after)
        if kind not in _RECORD_KINDS:
            log_event(log, "forget_list.unknown_kind")
            return 0
        at = entry.get("at") or now_iso()
        record_id = entry["record_id"]
        n = 0
        # 1. 标记；forget_epoch 加一（等模型的提取就不会存 raw）
        for m in entry.get("marks", []):
            n += self._insert_mark(m, at)
        self._conn.execute("UPDATE forget_epoch SET n = n + 1 WHERE id=1")
        for drop in self.any_drops:
            drop()
        # 2. 记录本身
        try:
            rec = self._memory.get(record_id)
        except KeyError:
            rec = None
        if rec is not None and rec.status is not RecordStatus.DELETED:
            self._memory.erase(f"forget:{record_id}:v{rec.version}", record_id, "forget")
            n += 1
        # 3. 提到它的消息、它的撤销卡
        self._scrub_record(record_id, after)
        self._conn.execute("UPDATE extraction_jobs SET raw=NULL WHERE raw IS NOT NULL")
        if self._has_table("exam_answers"):
            self._conn.execute("DELETE FROM exam_answers WHERE score='{}'")
        # 5. 派生自它的记录
        for did in self._derived_from(record_id):
            d = self._memory.get(did)
            if d.status not in (RecordStatus.DELETED, RecordStatus.DISABLED):
                self._memory.set_status(f"forget:{record_id}:derived:{did}:v{d.version}", did, d.version,
                                        RecordStatus.DISABLED, "forgotten_basis")
                after.disabled.append(did)
                n += 1
            self._scrub_record(did, after)
        # 6. 同一路径的其他版本也带上标记；找不回位置的暂停
        self._carry({m["rel_path"] for m in entry.get("marks", []) if m.get("kind") == "material"
                     and m.get("rel_path")}, after)
        # 7. 连同出处
        if kind == "record_and_source":
            gone_entries: list[int] = []
            for eid in entry.get("entries", []):
                e = self._entry_before(eid, at)
                if e is None:
                    continue
                if not e.deleted:
                    self._history.delete(eid)
                    n += 1
                if self._has_table("routed_ops"):
                    self._conn.execute("UPDATE routed_ops SET groups='{}' WHERE entry_id=?", (eid,))
                self._scrub_questions("q.entry_id=?", eid)
                gone_entries.append(eid)
            if gone_entries:
                if self._has_table("entries") and self._has_table("context_ledger"):
                    from megent.memory.recall import drop_from_layer2
                    for eid in gone_entries:
                        drop_from_layer2(self._conn, "history", str(eid))
                for drop in self.entry_drops:
                    drop(list(gone_entries))
            gone_materials: list[str] = []
            for m in entry.get("materials", []):
                try:
                    mat = self._materials.get(m["id"])
                except KeyError:
                    continue
                chunk_ids = {chunk.id for chunk in self._materials.chunks(mat.id)}
                chunk_ids.update(m.get("chunk_ids", []))
                if mat.status != "deleted":
                    self._materials.delete(mat.id)
                    after.deleted_materials.append(mat.id)
                    n += 1
                gone_materials.append(mat.id)
                if chunk_ids:
                    if self._has_table("entries") and self._has_table("context_ledger"):
                        from megent.memory.recall import drop_from_layer2
                        for cid in sorted(chunk_ids):
                            drop_from_layer2(self._conn, "material", f"c{cid}")
                    self._conn.execute(
                        "UPDATE ask_items SET status='void', seed='', ask_after=NULL, updated_at=? "
                        "WHERE origin='said_vs_did' AND EXISTS (SELECT 1 FROM json_each(related_ids) r "
                        "JOIN json_each(?) chunks ON r.value='c' || chunks.value)",
                        (now_iso(), json.dumps(sorted(chunk_ids))))
                self._scrub_questions("EXISTS (SELECT 1 FROM json_each(q.material_ids) WHERE value=?)", mat.id)
                self._exam_drop(mat.id)
            n += self._drop_shared(record_id, gone_entries, gone_materials, after)
        return n

    def _scrub_record(self, record_id: str, after: _After) -> None:
        self._scrub_outgoing(record_id, after)
        self._void_cards(record_id)
        self._asklist.scrub_record(record_id)
        self._scrub_questions(
            "EXISTS (SELECT 1 FROM json_each(q.record_ids) WHERE value=?) "
            "OR q.ask_item_id IN (SELECT a.id FROM ask_items a WHERE a.record_id=? "
            "OR EXISTS (SELECT 1 FROM json_each(a.related_ids) WHERE value=?))",
            record_id, record_id, record_id)
        self._conn.execute("DELETE FROM context_ledger WHERE kind='memory' AND object_id=?", (record_id,))
        if self._has_table("sketch_lines"):
            self._conn.execute("DELETE FROM sketch_lines WHERE EXISTS "
                               "(SELECT 1 FROM json_each(record_ids) WHERE value=?)", (record_id,))
        if self._has_table("draft_items"):
            self._conn.execute("UPDATE draft_items SET text='' WHERE record_id=? AND text<>''", (record_id,))
        self._exam_drop_record(record_id)
        for drop in self.record_drops:
            drop(record_id)

    def _scrub_questions(self, where: str, *params) -> None:
        if not self._has_table("questions"):
            return
        rows = self._conn.execute(
            f"WITH RECURSIVE affected(id) AS (SELECT q.id FROM questions q WHERE q.text<>'' AND ({where}) "
            "UNION SELECT child.id FROM questions child JOIN affected a "
            "WHERE child.text<>'' AND a.id IN (SELECT value FROM json_each(child.question_ids))) "
            "SELECT q.id, q.entry_id, q.outgoing_id, m.rowid, q.session_id, q.text "
            "FROM affected a JOIN questions q ON q.id=a.id LEFT JOIN question_fts_map m ON m.question_id=q.id",
            params).fetchall()
        for qid, eid, oid, rowid, sid, text in rows:
            if rowid is not None:
                self._conn.execute("DELETE FROM question_fts WHERE rowid=?", (rowid,))
                self._conn.execute("DELETE FROM question_fts_map WHERE rowid=?", (rowid,))
            self._conn.execute("UPDATE questions SET text='', record_ids='[]', material_ids='[]', question_ids='[]' "
                               "WHERE id=?", (qid,))
            self._conn.execute("UPDATE copyme_state SET question_id=NULL WHERE question_id=?", (qid,))
            if self._conn.execute("SELECT 1 FROM entries WHERE id=? AND session_id=? AND kind='model_text'",
                                  (eid, sid)).fetchone():
                self._history.delete(eid)
            if oid is None:
                # 旧问题的消息没有显式引用，按本会话和精确正文定位。
                outgoing = [r[0] for r in self._conn.execute(
                    "SELECT o.id FROM outgoing o JOIN sessions s ON s.task_id=o.task_id "
                    "WHERE s.id=? AND o.kind='text' AND json_extract(o.body,'$.text')=?", (sid, text))]
            else:
                outgoing = [oid]
            for outgoing_id in outgoing:
                scrub_outgoing_message(self._conn, outgoing_id)

    def _apply_switch(self, entry: dict, after: _After) -> int:
        sw = "material" if entry["kind"] == "material_switch" else "folder"
        cur = self._conn.execute("INSERT OR IGNORE INTO learn_switches (kind, key, at) VALUES (?,?,?)",
                                 (sw, entry["key"], entry.get("at") or now_iso()))
        self._carry({m["rel_path"] for m in entry.get("materials", []) if m.get("rel_path")}, after)
        return cur.rowcount

    def _insert_mark(self, m: dict, at: str) -> int:
        if m.get("kind") == "entry":
            # 恢复到更早的快照后，对话记录编号可能被新消息重用：只给忘掉之前就有的那条加标记
            if self._entry_before(m.get("entry_id"), at) is None:
                return 0
            if self._conn.execute(
                    "SELECT 1 FROM no_relearn WHERE kind='entry' AND entry_id=? AND char_start=? AND char_end=?",
                    (m["entry_id"], m["char_start"], m["char_end"])).fetchone():
                return 0
            self._conn.execute(
                "INSERT INTO no_relearn (kind, entry_id, char_start, char_end, at) VALUES ('entry',?,?,?,?)",
                (m["entry_id"], m["char_start"], m["char_end"], now_iso()))
            return 1
        if m.get("kind") == "material":
            if self._conn.execute(
                    "SELECT 1 FROM no_relearn WHERE kind='material' AND fingerprint IS ? AND chunk_loc IS ? "
                    "AND char_start=? AND char_end=?",
                    (m.get("fingerprint"), m.get("chunk_loc"), m["char_start"], m["char_end"])).fetchone():
                return 0
            self._conn.execute(
                "INSERT INTO no_relearn (kind, fingerprint, chunk_loc, char_start, char_end, rel_path, text_hash, "
                "text_len, at) VALUES ('material',?,?,?,?,?,?,?,?)",
                (m.get("fingerprint"), m.get("chunk_loc"), m["char_start"], m["char_end"], m.get("rel_path"),
                 m.get("text_hash"), m.get("text_len"), now_iso()))
            return 1
        return 0

    def _entry_before(self, entry_id, at: str):
        if entry_id is None:
            return None
        try:
            e = self._history.get(entry_id)
        except KeyError:
            return None
        return e if e.created_at <= at else None

    def _scrub_outgoing(self, record_id: str, after: _After) -> None:
        """正文 record_ids 里有这条的消息：正文换成"已经忘掉了"，还没发的作废；文件消息改成文字。"""
        # 旧导出只登记了可见条目，无法确定模型结论用了哪些记录。
        legacy = (" OR (o.kind='file' AND json_extract(o.body,'$.draft_id') IS NULL AND EXISTS "
                  "(SELECT 1 FROM drafts d WHERE d.file_path=json_extract(o.body,'$.path')))"
                  if self._has_table("drafts") else "")
        rows = self._conn.execute(
            "SELECT o.id, o.kind, json_extract(o.body,'$.path') FROM outgoing o "
            "WHERE o.kind IN ('file','text') AND (EXISTS "
            "(SELECT 1 FROM json_each(o.body,'$.record_ids') WHERE value=?)" + legacy + ")",
            (record_id,)).fetchall()
        for oid, kind, path in rows:
            if kind == str(OutgoingKind.FILE) and isinstance(path, str):
                after.export_files.append(path)
                if self._has_table("forgotten_exports"):
                    self._conn.execute("INSERT OR IGNORE INTO forgotten_exports(path) VALUES (?)", (path,))
            scrub_outgoing_message(self._conn, oid)

    def _void_cards(self, record_id: str) -> None:
        """这条记录还开着的撤销卡（Task 12）作废；发件箱里还没发的卡由发送方按"卡已不开"作废。"""
        self._conn.execute(
            "UPDATE cards SET status='void' WHERE kind=? AND status='open' "
            "AND json_extract(data, '$.record_id')=?", (UNDO_CARD, record_id))

    def _derived_from(self, record_id: str) -> list[str]:
        out = []
        for rid, df in self._conn.execute(
                "SELECT id, derived_from FROM memory_records WHERE instr(derived_from, ?) > 0 ORDER BY seq",
                (record_id,)):
            try:
                if record_id in json.loads(df):
                    out.append(rid)
            except json.JSONDecodeError:
                continue
        return out

    def _carry(self, rel_paths: set[str], after: _After) -> None:
        for rel in sorted(rel_paths):
            before = {r[0] for r in self._conn.execute("SELECT id FROM materials WHERE status='paused'")}
            for mid in self._materials.carry_marks(rel):
                if mid not in before and mid not in after.paused:
                    after.paused.append(mid)

    def _drop_shared(self, record_id: str, entries: list[int], materials: list[str], after: _After) -> int:
        """别的记录也引用了被删的来源：删掉那些来源行和同一 ord 的引用原文；停用并建 rebuild 作业
        （一条都不剩的，rebuild_items 返回 None，作业直接 done）。"""
        if not entries and not materials:
            return 0
        conds, params = [], []
        if entries:
            ph = ",".join("?" * len(entries))
            conds += [f"entry_id IN ({ph})", f"confirm_entry_id IN ({ph})"]
            params += [*entries, *entries]
        if materials:
            conds.append(f"material_id IN ({','.join('?' * len(materials))})")
            params += materials
        rows = self._conn.execute(
            f"SELECT record_id, ord FROM memory_sources WHERE record_id<>? AND ({' OR '.join(conds)}) "
            "ORDER BY record_id, ord", (record_id, *params)).fetchall()
        by_record: dict[str, list[int]] = {}
        for rid, ordv in rows:
            by_record.setdefault(rid, []).append(ordv)
        n = 0
        for rid, ords in by_record.items():
            rec = self._memory.get(rid)
            if rec.status is RecordStatus.DELETED:
                continue
            res = self._memory.remove_sources(f"forget:{record_id}:drop:{rid}:v{rec.version}", rid, ords,
                                              "source_gone")
            n += 1
            if rec.status in _REBUILD_FROM or rec.status is RecordStatus.SUPERSEDED:
                self._memory.set_status(f"forget:{record_id}:disable:{rid}:v{res.version}", rid, res.version,
                                        RecordStatus.DISABLED, "source_gone")
                after.disabled.append(rid)
                self._scrub_record(rid, after)
                # 一条来源都不剩的也建作业（Task 14 的测试要求）：rebuild_items 返回 None，作业直接 done、不调模型
                pending = self._conn.execute(
                    "SELECT 1 FROM extraction_jobs WHERE kind='rebuild' AND ref=? AND state='pending'",
                    (rid,)).fetchone()
                if rec.status in _REBUILD_FROM and not pending:
                    self._conn.execute(
                        "INSERT INTO extraction_jobs (id, kind, ref, state, created_at) VALUES (?,?,?,?,?)",
                        (new_job_id(), "rebuild", rid, "pending", now_iso()))
        return n

    def _has_table(self, name: str) -> bool:
        return self._conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                  (name,)).fetchone() is not None

    # ---- 提交之后 ----

    def _after_commit(self, entry: dict, after: _After, *, delete_all_originals: bool) -> None:
        record_id = entry.get("record_id") if entry.get("kind") in _RECORD_KINDS else None
        if record_id is not None:
            self._sketch_drop(record_id)
        for rid in after.disabled:
            self._sketch_drop(rid)
        for p in after.export_files:
            self._unlink_inside(Path(p), self._paths.exports_dir)
        if entry.get("kind") == "record_and_source":
            for m in entry.get("materials", []):
                # 第一次忘掉（含崩溃后重做）删原件；恢复后重做只删这次才删掉的材料的原件，
                # 免得把你后来放回同一路径的新文件删了
                if not delete_all_originals and m["id"] not in after.deleted_materials:
                    continue
                rel = m.get("rel_path") or ""
                if rel.startswith("@"):          # 本机可选来源（@ai_memory、@downloads）和你加的文件夹（@picked）不在导入目录里：原件不删
                    continue
                self._unlink_inside(self._paths.import_dir / rel, self._paths.import_dir)

    @staticmethod
    def _unlink_inside(path: Path, root: Path) -> None:
        try:
            target = path.resolve()
            base = root.resolve()
            if target == base or not target.is_relative_to(base):
                log_event(log, "forget.file_outside", root=root.name)
                return
            if target.is_file():
                target.unlink()
        except OSError as e:
            log_event(log, "forget.file_delete_failed", error_type=type(e).__name__)
