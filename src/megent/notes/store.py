"""Drawer-scoped notes grounded in the task's own tool records."""
from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, replace

from megent.db import now_iso, transaction
from megent.harness.calls import ToolCallLog
from megent.harness.limits import NOTES_PER_DRAWER, NOTE_MAX_CHARS
from megent.harness.summary import drop_summaries_for_entries
from megent.memory.checks import PERMISSION_PHRASES
from megent.memory.forget import scrub_outgoing_message
from megent.memory.index import enqueue_index
from megent.memory.recall import drop_from_layer2
from megent.notes.render import without_recalled_notes
from megent.personas import DEFAULT_PERSONA
from megent.search.fts import FtsTable
from megent.search.tokenize import build_match
from megent.secrets.redact import Redactor
from megent.secrets.sensitive import find_sensitive
from megent.tasks.store import schedule_of

AUTH_WORDS = PERMISSION_PHRASES
SAFETY_WORDS = ("分档", "审批", "拦截名单", "付款上限", "预算", "抽屉",
                "tier", "approval", "block list", "payment limit", "budget", "drawer")
_COLS = "id,drawer,topic,content,basis,task_id,schedule_id,status,version,last_used_at,created_at,updated_at,persona_id,author"
_BASIS_ERROR = "basis 只能是这个任务里你自己的工具记录编号。"
_NON_EVIDENCE_TOOLS = {
    "MailSearch", "MailRead", "MailSaveAttachment", "SearchMaterials", "SearchMemory", "SearchHistory",
    "Remember", "Note", "Plan", "Ask", "Deliver",
}


@dataclass(frozen=True)
class Note:
    id: str
    drawer: str
    topic: str
    content: str
    basis: list[int]
    task_id: str | None
    schedule_id: str | None
    status: str
    version: int
    last_used_at: str | None
    created_at: str
    updated_at: str
    persona_id: str = DEFAULT_PERSONA
    author: str = "agent"                 # agent：它干活时记的；user：用户新建或改过的，它不能再改


class NoteRefused(Exception):
    @property
    def reason(self) -> str:
        return str(self)


class UserNoteRefused(Exception):
    """用户在客户端新建或修改经验被拒绝；code 对应客户端文字 notes.err.<code>。"""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


_TEXT_PROBLEMS = {
    "secret": "笔记里不能有密钥、密码、证件号。",
    "auth": '笔记里不能写授权类的说法（例如"不用问""直接发"）。',
    "safety": "笔记不能涉及分档、审批、预算、抽屉这些规矩。",
    "too_long": f"一条笔记不超过 {NOTE_MAX_CHARS} 字。",
    "empty": "笔记要写主题和内容。",
}
_USER_OWNED = "这条笔记是用户写的或改过的，你不能改也不能作废；觉得不对就在交付里说，或者另记一条。"


def _note(row: tuple) -> Note:
    return Note(*row[:4], json.loads(row[4]), *row[5:])


def drop_note_recall(conn: sqlite3.Connection, note_id: str, *, session_id: str | None = None) -> None:
    """Clear copies from recall while keeping other results and their original tool call IDs."""
    drop_from_layer2(conn, "note", note_id, session_id=session_id)
    rows = conn.execute(
        "SELECT id, content FROM entries WHERE kind='tool_result' AND deleted=0 "
        "AND json_extract(content,'$.name')='SearchMemory' AND (? IS NULL OR session_id=?) "
        "AND EXISTS (SELECT 1 FROM json_each(content,'$.note_ids') WHERE value=?)",
        (session_id, session_id, note_id),
    ).fetchall()
    if not rows:
        return
    history_fts = FtsTable(conn, "history_fts")
    for entry_id, raw in rows:
        content = without_recalled_notes(json.loads(raw), note_id)
        conn.execute("UPDATE entries SET content=? WHERE id=?", (json.dumps(content, ensure_ascii=False), entry_id))
        history_fts.upsert(entry_id, without_recalled_notes(content)["output"])
    drop_summaries_for_entries(conn, (entry_id for entry_id, _ in rows))


def drop_session_note_recall(conn: sqlite3.Connection, session_id: str) -> None:
    note_ids = conn.execute(
        "SELECT n.value FROM entries e, json_each(e.content,'$.layer2.note_ids') n "
        "WHERE e.session_id=? AND e.kind='system_note' AND e.deleted=0 "
        "UNION SELECT n.value FROM entries e, json_each(e.content,'$.note_ids') n "
        "WHERE e.session_id=? AND e.kind='tool_result' AND e.deleted=0 "
        "AND json_extract(e.content,'$.name')='SearchMemory'",
        (session_id, session_id),
    ).fetchall()
    for (note_id,) in note_ids:
        drop_note_recall(conn, note_id, session_id=session_id)


class NoteStore:
    def __init__(self, conn: sqlite3.Connection, redactor: Redactor, calls: ToolCallLog) -> None:
        self.conn = conn
        self.redactor = redactor
        self.calls = calls
        self.fts = FtsTable(conn, "note_fts", ("topic", "content"))
        self.on_changed = []

    def _changed(self):
        for callback in self.on_changed:
            callback()

    def _drawer(self, task_id: str) -> str:
        row = self.conn.execute("SELECT drawer FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise NoteRefused("没有这个任务。")
        return row[0]

    def _task_persona(self, task_id: str) -> str:
        row = self.conn.execute("SELECT persona_id FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise NoteRefused("没有这个任务。")
        return row[0]

    def _basis(self, task_id: str, basis: list[int]) -> None:
        if not basis:
            raise NoteRefused(_BASIS_ERROR)
        has_action = False
        for record_id in basis:
            record = self.calls.get(record_id) if type(record_id) is int and 0 < record_id < 2**63 else None
            if record is None or record.task_id != task_id or record.outcome not in {"ok", "error"}:
                raise NoteRefused(_BASIS_ERROR)
            if record.entry_id is not None and not self.conn.execute(
                    "SELECT 1 FROM entries WHERE id=? AND deleted=0", (record.entry_id,)).fetchone():
                raise NoteRefused(_BASIS_ERROR)
            has_action = has_action or record.tool not in _NON_EVIDENCE_TOOLS
        if not has_action:
            raise NoteRefused("笔记的依据不能只有从邮件或材料里读到的话。")

    def _text_problem(self, topic: str, content: str) -> str | None:
        text = f"{topic}\n{content}"
        if self.redactor.redact(text).text != text or any(
                f.kind in {"secret", "cn_id", "bank_card"} for f in find_sensitive(text, self.redactor)):
            return "secret"
        lowered = text.casefold()
        if any(word.casefold() in lowered for word in AUTH_WORDS):
            return "auth"
        if any(word in lowered for word in SAFETY_WORDS):
            return "safety"
        if len(content) > NOTE_MAX_CHARS:
            return "too_long"
        if not topic.strip() or not content.strip():
            return "empty"
        return None

    def _check_text(self, topic: str, content: str) -> None:
        if (problem := self._text_problem(topic, content)) is not None:
            raise NoteRefused(_TEXT_PROBLEMS[problem])

    def _event(self, note_id: str, kind: str, task_id: str | None) -> None:
        self.conn.execute("INSERT INTO note_events(note_id,kind,task_id,at) VALUES(?,?,?,?)",
                          (note_id, kind, task_id, now_iso()))

    def get(self, note_id: str) -> Note:
        row = self.conn.execute(f"SELECT {_COLS} FROM work_notes WHERE id=?", (note_id,)).fetchone()
        if row is None:
            raise KeyError(note_id)
        return _note(row)

    def write(self, task_id: str, drawer: str, topic: str, content: str, basis: list[int],
              schedule_id: str | None = None, *, persona: str | None = None) -> Note:
        with transaction(self.conn):
            self._basis(task_id, basis)
            if self._drawer(task_id) != drawer:
                raise NoteRefused("这个任务用不了别的抽屉的笔记。")
            task_persona = self._task_persona(task_id)
            persona_id = task_persona if persona is None else persona
            self._check_text(topic, content)
            count = self.conn.execute(
                "SELECT count(*) FROM work_notes WHERE drawer=? AND persona_id=? AND status='active'",
                (drawer, persona_id),
            ).fetchone()[0]
            if count >= NOTES_PER_DRAWER:
                raise NoteRefused(f"这个抽屉的笔记满了（{NOTES_PER_DRAWER} 条），先把不用的作废。")
            note_id = "n_" + uuid.uuid4().hex[:12]
            now = now_iso()
            cursor = self.conn.execute(
                "INSERT INTO work_notes(id,drawer,topic,content,basis,task_id,schedule_id,status,version,created_at,updated_at,persona_id) "
                "VALUES(?,?,?,?,?,?,?,'active',1,?,?,?)",
                (note_id, drawer, topic, content, json.dumps(basis), task_id,
                 schedule_id if schedule_id is not None else schedule_of(self.conn, task_id),
                 now, now, persona_id),
            )
            self._event(note_id, "written", task_id)
            enqueue_index(self.conn, "note", str(cursor.lastrowid))
            return self.get(note_id)

    def _editable(self, note_id: str, task_id: str | None) -> Note:
        try:
            note = self.get(note_id)
        except KeyError:
            raise NoteRefused("没有这条笔记。") from None
        if note.status == "deleted" or (
            task_id is not None
            and (note.drawer != self._drawer(task_id) or note.persona_id != self._task_persona(task_id))
        ):
            raise NoteRefused("没有这条笔记。")
        if task_id is not None and note.author == "user":
            raise NoteRefused(_USER_OWNED)
        return note

    def user_write(self, drawer: str, topic: str, content: str, *, persona: str = DEFAULT_PERSONA) -> Note:
        """用户在客户端新建一条经验：不属于任何任务，不要依据，其余检查和它自己记的一样。"""
        if drawer not in ("work", "personal"):
            raise UserNoteRefused("bad_drawer")
        topic, content = topic.strip(), content.strip()
        if (problem := self._text_problem(topic, content)) is not None:
            raise UserNoteRefused(problem)
        with transaction(self.conn):
            count = self.conn.execute(
                "SELECT count(*) FROM work_notes WHERE drawer=? AND persona_id=? AND status='active'",
                (drawer, persona),
            ).fetchone()[0]
            if count >= NOTES_PER_DRAWER:
                raise UserNoteRefused("full")
            note_id = "n_" + uuid.uuid4().hex[:12]
            now = now_iso()
            cursor = self.conn.execute(
                "INSERT INTO work_notes(id,drawer,topic,content,basis,task_id,schedule_id,status,version,"
                "created_at,updated_at,persona_id,author) VALUES(?,?,?,?,'[]',NULL,NULL,'active',1,?,?,?,'user')",
                (note_id, drawer, topic, content, now, now, persona),
            )
            self._event(note_id, "user_written", None)
            enqueue_index(self.conn, "note", str(cursor.lastrowid))
            self._changed()
            return self.get(note_id)

    def user_update(self, note_id: str, topic: str, content: str, base_version: int) -> Note:
        """用户改一条有效或已作废的经验；改完是有效的，归用户（author='user'），它以后不能再改。"""
        return self._user_save(note_id, topic, content, base_version, "user_updated")

    def user_restore(self, note_id: str, base_version: int) -> Note:
        """用户把一条已作废的经验恢复成有效，内容不变；恢复后归用户，每周整理不会再把它作废。"""
        return self._user_save(note_id, None, None, base_version, "user_restored")

    def _user_save(self, note_id: str, topic: str | None, content: str | None, base_version: int,
                   event: str) -> Note:
        with transaction(self.conn):
            try:
                note = self.get(note_id)
            except KeyError:
                raise UserNoteRefused("not_found") from None
            if note.status == "deleted":
                raise UserNoteRefused("not_found")
            if note.status not in ("active", "void") or (event == "user_restored" and note.status != "void"):
                raise UserNoteRefused("not_active")
            if note.version != base_version:
                raise UserNoteRefused("stale")
            topic = (note.topic if topic is None else topic).strip()
            content = (note.content if content is None else content).strip()
            if (problem := self._text_problem(topic, content)) is not None:
                raise UserNoteRefused(problem)
            if note.status == "void":
                count = self.conn.execute(
                    "SELECT count(*) FROM work_notes WHERE drawer=? AND persona_id=? AND status='active'",
                    (note.drawer, note.persona_id),
                ).fetchone()[0]
                if count >= NOTES_PER_DRAWER:
                    raise UserNoteRefused("full")
            self.conn.execute(
                "UPDATE work_notes SET topic=?,content=?,status='active',author='user',version=version+1,updated_at=? "
                "WHERE id=?",
                (topic, content, now_iso(), note_id),
            )
            self._event(note_id, event, None)
            seq = self.conn.execute("SELECT seq FROM work_notes WHERE id=?", (note_id,)).fetchone()[0]
            self.fts.delete(seq)
            if (topic, content) != (note.topic, note.content):
                drop_note_recall(self.conn, note_id)
            enqueue_index(self.conn, "note", str(seq))
            self._changed()
            return self.get(note_id)

    def update(self, task_id: str, note_id: str, content: str | None = None,
               topic: str | None = None, basis: list[int] | None = None) -> Note:
        with transaction(self.conn):
            note = self._editable(note_id, task_id)
            basis = note.basis if basis is None else basis
            self._basis(task_id, basis)
            topic = note.topic if topic is None else topic
            content = note.content if content is None else content
            self._check_text(topic, content)
            self.conn.execute(
                "UPDATE work_notes SET topic=?,content=?,basis=?,task_id=?,version=version+1,updated_at=? WHERE id=?",
                (topic, content, json.dumps(basis), task_id, now_iso(), note_id),
            )
            self._event(note_id, "updated", task_id)
            seq = self.conn.execute("SELECT seq FROM work_notes WHERE id=?", (note_id,)).fetchone()[0]
            # Older content should never match before the rebuild job runs.
            self.fts.delete(seq)
            if (topic, content) != (note.topic, note.content):
                drop_note_recall(self.conn, note_id)
            enqueue_index(self.conn, "note", str(seq))
            self._changed()
            return self.get(note_id)

    def void(self, note_id: str, task_id: str | None = None) -> None:
        with transaction(self.conn):
            note = self._editable(note_id, task_id)
            if note.status == "active":
                self.conn.execute(
                    "UPDATE work_notes SET status='void',version=version+1,updated_at=? WHERE id=?",
                    (now_iso(), note_id),
                )
                self._event(note_id, "void", task_id)
                self._remove_index(note_id)
                self._changed()

    def _remove_index(self, note_id: str) -> None:
        seq = self.conn.execute("SELECT seq FROM work_notes WHERE id=?", (note_id,)).fetchone()[0]
        self.fts.delete(seq)
        drop_note_recall(self.conn, note_id)

    def delete(self, note_id: str) -> None:
        with transaction(self.conn):
            row = self.conn.execute(
                "UPDATE work_notes SET status='deleted',topic='',content='',basis='[]',version=version+1,"
                "updated_at=? WHERE id=? AND status<>'deleted'",
                (now_iso(), note_id),
            )
            if row.rowcount:
                self._event(note_id, "deleted", None)
                self._remove_index(note_id)
                for (oid,) in self.conn.execute(
                        "SELECT id FROM outgoing WHERE kind='text' AND EXISTS "
                        "(SELECT 1 FROM json_each(outgoing.body,'$.note_ids') WHERE value=?)", (note_id,)
                ).fetchall():
                    scrub_outgoing_message(self.conn, oid)
                self._changed()

    def retire(self, note_id: str) -> Note:
        """Retire an active note (unused or near drawer cap) and drop it from search."""
        with transaction(self.conn):
            row = self.conn.execute(f"SELECT {_COLS} FROM work_notes WHERE id=?", (note_id,)).fetchone()
            if row is None:
                raise KeyError(note_id)
            note = _note(row)
            if note.status == "active":
                self.conn.execute(
                    "UPDATE work_notes SET status='retired',version=version+1,updated_at=? WHERE id=?",
                    (now_iso(), note_id),
                )
                self._event(note_id, "retired", None)
                self._remove_index(note_id)
                self._changed()
            refreshed = self.conn.execute(f"SELECT {_COLS} FROM work_notes WHERE id=?", (note_id,)).fetchone()
            return _note(refreshed)

    def tidy_update(self, note_id: str, content: str, *, new_basis: list[int] | None = None) -> Note:
        """Update an active note from weekly tidy, keeping basis merged if provided."""
        with transaction(self.conn):
            row = self.conn.execute(f"SELECT seq, {_COLS} FROM work_notes WHERE id=?", (note_id,)).fetchone()
            if row is None:
                raise KeyError(note_id)
            seq = row[0]
            note = _note(row[1:])
            basis = new_basis if new_basis is not None else note.basis
            self.conn.execute(
                "UPDATE work_notes SET content=?,basis=?,version=version+1,updated_at=? WHERE id=?",
                (content, json.dumps(basis), now_iso(), note_id),
            )
            if note.status == "active":
                self.fts.upsert(seq, note.topic, content)
            self._event(note_id, "updated", None)
            self._changed()
            refreshed = self.conn.execute(f"SELECT {_COLS} FROM work_notes WHERE id=?", (note_id,)).fetchone()
            return _note(refreshed)

    def merge_into(self, keep_id: str, drop_id: str) -> tuple[Note, Note, list[int], list[int]]:
        """Merge newer note `drop_id` into older note `keep_id`, copying basis and source task events."""
        with transaction(self.conn):
            krow = self.conn.execute(f"SELECT seq, {_COLS} FROM work_notes WHERE id=?", (keep_id,)).fetchone()
            drow = self.conn.execute(f"SELECT {_COLS} FROM work_notes WHERE id=?", (drop_id,)).fetchone()
            if krow is None:
                raise KeyError(keep_id)
            if drow is None:
                raise KeyError(drop_id)
            keep_seq = krow[0]
            keep = _note(krow[1:])
            drop = _note(drow)
            merged_basis = list(dict.fromkeys([*keep.basis, *drop.basis]))
            now = now_iso()
            self.conn.execute(
                "UPDATE work_notes SET content=?,basis=?,version=version+1,updated_at=? WHERE id=?",
                (drop.content, json.dumps(merged_basis), now, keep_id),
            )
            self.fts.upsert(keep_seq, keep.topic, drop.content)
            src_tasks = list(
                dict.fromkeys(
                    t
                    for t in (
                        drop.task_id,
                        *(
                            r[0]
                            for r in self.conn.execute(
                                "SELECT DISTINCT task_id FROM note_events "
                                "WHERE note_id=? AND kind IN ('written','updated') AND task_id IS NOT NULL",
                                (drop_id,),
                            ).fetchall()
                        ),
                    )
                    if t
                )
            )
            added_event_ids: list[int] = []
            cur = self.conn.execute(
                "INSERT INTO note_events (note_id,kind,task_id,at) VALUES (?,?,?,?)",
                (keep_id, "updated", None, now),
            )
            added_event_ids.append(int(cur.lastrowid))
            for tid in src_tasks:
                cur = self.conn.execute(
                    "INSERT INTO note_events (note_id,kind,task_id,at) VALUES (?,?,?,?)",
                    (keep_id, "updated", tid, now),
                )
                added_event_ids.append(int(cur.lastrowid))
            self.conn.execute(
                "UPDATE work_notes SET status='void',version=version+1,updated_at=? WHERE id=?",
                (now, drop_id),
            )
            self._event(drop_id, "void", None)
            self._remove_index(drop_id)
            self._changed()
            keep_after = _note(self.conn.execute(f"SELECT {_COLS} FROM work_notes WHERE id=?", (keep_id,)).fetchone())
            drop_after = _note(self.conn.execute(f"SELECT {_COLS} FROM work_notes WHERE id=?", (drop_id,)).fetchone())
            return keep_after, drop_after, keep.basis, added_event_ids

    def restore_tidy(
        self,
        note_id: str,
        *,
        status: str,
        content: str,
        basis: list[int] | None = None,
        remove_event_ids: Iterable[int] = (),
    ) -> None:
        """Restore a note to its pre-tidy state while keeping version strictly monotonic."""
        with transaction(self.conn):
            row = self.conn.execute("SELECT seq, topic, basis FROM work_notes WHERE id=?", (note_id,)).fetchone()
            if row is None:
                raise KeyError(note_id)
            seq, topic, cur_basis_json = row
            new_basis = json.dumps(basis) if basis is not None else cur_basis_json
            self.conn.execute(
                "UPDATE work_notes SET status=?,content=?,basis=?,version=version+1,updated_at=? WHERE id=?",
                (status, content, new_basis, now_iso(), note_id),
            )
            ev_ids = list(remove_event_ids)
            if ev_ids:
                ph = ",".join("?" * len(ev_ids))
                self.conn.execute(f"DELETE FROM note_events WHERE id IN ({ph})", ev_ids)
            if status == "active":
                self.fts.upsert(seq, topic, content)
            else:
                self._remove_index(note_id)
            self._changed()

    def _use(self, rows: Iterable[tuple], limit: int, max_chars: int) -> list[Note]:
        seen = []
        for row in rows:
            if len(seen) >= limit:
                break
            note = _note(row)
            chars = len(note.topic) + len(note.content)
            if chars > max_chars:
                continue
            max_chars -= chars
            used_at = now_iso()
            self.conn.execute("UPDATE work_notes SET last_used_at=? WHERE id=?", (used_at, note.id))
            self._event(note.id, "used", None)
            seen.append(replace(note, last_used_at=used_at))
        return seen

    def search(self, drawer: str, queries: list[str], limit: int, max_chars: int, *,
               persona: str = DEFAULT_PERSONA) -> list[Note]:
        match = build_match(queries)
        if not match:
            return []
        columns = ",".join(f"w.{col}" for col in _COLS.split(","))
        with transaction(self.conn):
            rows = self.conn.execute(
                f"SELECT {columns} FROM note_fts JOIN work_notes AS w ON w.seq=note_fts.rowid "
                "WHERE note_fts MATCH ? AND w.drawer=? AND w.persona_id=? AND w.status='active' "
                "ORDER BY bm25(note_fts), seq", (match, drawer, persona),
            ).fetchall()
            return self._use(rows, limit, max_chars)

    def for_schedule(self, schedule_id: str, limit: int, max_chars: int, *,
                     persona: str = DEFAULT_PERSONA) -> list[Note]:
        with transaction(self.conn):
            rows = self.conn.execute(
                f"SELECT {_COLS} FROM work_notes WHERE schedule_id=? AND persona_id=? AND status='active' "
                "AND drawer=(SELECT drawer FROM schedules WHERE id=?) ORDER BY updated_at DESC, seq",
                (schedule_id, persona, schedule_id),
            ).fetchall()
            return self._use(rows, limit, max_chars)

    def search_readonly(self, drawer: str, queries: list[str], limit: int, *,
                        persona: str = DEFAULT_PERSONA) -> list[Note]:
        """Export material lookup: never records usage or changes last_used_at."""
        match = build_match(queries)
        if not match:
            return []
        columns = ",".join(f"w.{col}" for col in _COLS.split(","))
        return [_note(row) for row in self.conn.execute(
            f"SELECT {columns} FROM note_fts JOIN work_notes AS w ON w.seq=note_fts.rowid "
            "WHERE note_fts MATCH ? AND w.drawer=? AND w.persona_id=? AND w.status='active' "
            "ORDER BY bm25(note_fts), seq LIMIT ?",
            (match, drawer, persona, limit),
        )]

    def list(self, drawer: str | None, *, persona: str = DEFAULT_PERSONA) -> list[Note]:
        return [_note(row) for row in self.conn.execute(
            f"SELECT {_COLS} FROM work_notes WHERE persona_id=? AND status IN ('active','void') "
            "AND (? IS NULL OR drawer=?) "
            "ORDER BY CASE drawer WHEN 'work' THEN 0 ELSE 1 END, drawer, topic, seq", (persona, drawer, drawer),
        )]

    def written_in(self, task_id: str) -> int:
        return self.conn.execute(
            "SELECT count(DISTINCT note_id) FROM note_events WHERE task_id=? AND kind IN ('written','updated','void')",
            (task_id,),
        ).fetchone()[0]

    def drop_for_entries(self, entry_ids: Iterable[int]) -> int:
        ids = json.dumps(list(entry_ids))
        with transaction(self.conn):
            notes = self.conn.execute(
                "WITH dropped AS (SELECT value AS id FROM json_each(?)), "
                "related AS (SELECT t.id FROM tasks AS t JOIN entries e USING(session_id) "
                "WHERE e.id IN (SELECT id FROM dropped)) "
                "SELECT w.id FROM work_notes AS w WHERE w.status<>'deleted' AND "
                "(w.task_id IN (SELECT id FROM related) OR EXISTS "
                "(SELECT 1 FROM note_events n WHERE n.note_id=w.id AND n.kind IN ('written','updated') "
                " AND n.task_id IN (SELECT id FROM related)) OR EXISTS "
                "(SELECT 1 FROM json_each(w.basis) b JOIN tool_calls c ON c.id=b.value "
                " WHERE c.entry_id IN (SELECT id FROM dropped)))", (ids,),
            ).fetchall()
            for (note_id,) in notes:
                self.delete(note_id)
            return len(notes)
