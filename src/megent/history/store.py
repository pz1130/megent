"""对话历史：每个内容块一条，组成一棵树，session_cursor 指向当前位置（第 8.3 节）。"""
from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from enum import StrEnum

from megent.db import now_iso, transaction
from megent.memory.index import enqueue_index
from megent.secrets.redact import Redactor

# 阶段 1 定为 20,000 字（附录 H）：单条工具输出超过就截断。
TOOL_RESULT_MAX_CHARS = 20_000


class EntryKind(StrEnum):
    USER_MESSAGE = "user_message"
    MODEL_TEXT = "model_text"
    MODEL_TOOL_CALL = "model_tool_call"
    TOOL_RESULT = "tool_result"
    COMPACTION = "compaction"
    TRUNCATION = "truncation"
    SYSTEM_NOTE = "system_note"
    MODEL_SWITCH = "model_switch"
    INTERRUPTED = "interrupted"


@dataclass(frozen=True)
class Entry:
    id: int
    session_id: str
    parent_id: int | None
    kind: EntryKind
    role: str
    channel: str | None
    content: dict
    as_msg_id: str | None
    as_block_id: str | None
    created_at: str
    deleted: bool


_COLS = ("id, session_id, parent_id, kind, role, channel, content, "
         "as_msg_id, as_block_id, created_at, deleted")


def _row_to_entry(r: tuple) -> Entry:
    return Entry(id=r[0], session_id=r[1], parent_id=r[2], kind=EntryKind(r[3]), role=r[4],
                 channel=r[5], content=json.loads(r[6]), as_msg_id=r[7], as_block_id=r[8],
                 created_at=r[9], deleted=bool(r[10]))


class HistoryStore:
    def __init__(self, conn: sqlite3.Connection, redactor: Redactor):
        self._conn = conn
        self.redactor = redactor      # 模型网关和工具网关用它脱敏（附录 G）

    def new_session(self, task_id: str, kind: str = "task") -> str:
        sid = "s_" + uuid.uuid4().hex[:12]
        with transaction(self._conn):
            self._conn.execute("INSERT INTO sessions (id, task_id, kind, created_at) VALUES (?, ?, ?, ?)",
                               (sid, task_id, kind, now_iso()))
            self._conn.execute("INSERT INTO session_cursor (session_id, entry_id) VALUES (?, NULL)", (sid,))
        return sid

    def _prepare(self, kind: EntryKind, content: dict) -> dict:
        content = dict(content)
        # 1. 二进制输出按 UTF-8 解码
        if kind is EntryKind.TOOL_RESULT and "output_bytes" in content:
            raw = content.pop("output_bytes")
            content["output"] = raw.decode("utf-8", errors="replace")
        # 2. 先脱敏（对完整内容）。工具调用的 input 是 JSON 字符串，单独处理以保证仍是合法 JSON
        call_input = content.pop("input", None) if kind is EntryKind.MODEL_TOOL_CALL else None
        content = self.redactor.redact_obj(content)
        if isinstance(call_input, str):
            content["input"] = self.redactor.redact_json(call_input).text
        elif call_input is not None:
            content["input"] = self.redactor.redact_obj(call_input)
        # 3. 再截断：顺序不能反，否则跨过截断处的私钥会被截成认不出的半段
        out = content.get("output")
        if kind is EntryKind.TOOL_RESULT and isinstance(out, str) and len(out) > TOOL_RESULT_MAX_CHARS:
            content["truncated_from"] = len(out)
            content["output"] = out[:TOOL_RESULT_MAX_CHARS]
        return content

    def append(self, session_id: str, kind: EntryKind, content: dict, *, role: str,
               channel: str | None = None, as_msg_id: str | None = None,
               as_block_id: str | None = None) -> int:
        with transaction(self._conn):
            prepared = self._prepare(kind, content)
            row = self._conn.execute("SELECT entry_id FROM session_cursor WHERE session_id = ?",
                                     (session_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown session {session_id}")
            cur = self._conn.execute(
                "INSERT INTO entries (session_id, parent_id, kind, role, channel, content, "
                "as_msg_id, as_block_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (session_id, row[0], str(kind), role, channel,
                 json.dumps(prepared, ensure_ascii=False), as_msg_id, as_block_id, now_iso()))
            eid = cur.lastrowid
            self._conn.execute("UPDATE session_cursor SET entry_id = ? WHERE session_id = ?",
                               (eid, session_id))
            enqueue_index(self._conn, "history", str(eid))
        return eid

    def get(self, entry_id: int) -> Entry:
        r = self._conn.execute(f"SELECT {_COLS} FROM entries WHERE id = ?", (entry_id,)).fetchone()
        if r is None:
            raise KeyError(entry_id)
        return _row_to_entry(r)

    def path_to_root(self, session_id: str) -> list[Entry]:
        rows = self._conn.execute(
            f"""WITH RECURSIVE p(id, session_id, parent_id, kind, role, channel, content,
                               as_msg_id, as_block_id, created_at, deleted) AS (
                  SELECT {_COLS} FROM entries
                   WHERE id = (SELECT entry_id FROM session_cursor WHERE session_id = ?)
                  UNION ALL
                  SELECT e.id, e.session_id, e.parent_id, e.kind, e.role, e.channel, e.content,
                         e.as_msg_id, e.as_block_id, e.created_at, e.deleted
                    FROM entries e JOIN p ON e.id = p.parent_id)
                SELECT * FROM p ORDER BY id""", (session_id,)).fetchall()
        return [_row_to_entry(r) for r in rows]

    def delete(self, entry_id: int) -> None:
        with transaction(self._conn):
            self._conn.execute("UPDATE entries SET content = ?, deleted = 1 WHERE id = ?",
                               (json.dumps({"deleted": True}), entry_id))
            enqueue_index(self._conn, "history", str(entry_id))

    def find_tool_call(self, session_id: str, call_id: str) -> Entry | None:
        r = self._conn.execute(
            f"SELECT {_COLS} FROM entries WHERE session_id = ? AND kind = ? AND as_block_id = ? "
            "ORDER BY id DESC LIMIT 1", (session_id, str(EntryKind.MODEL_TOOL_CALL), call_id)).fetchone()
        return _row_to_entry(r) if r else None

    def count(self, session_id: str) -> int:
        return self._conn.execute("SELECT COUNT(*) FROM entries WHERE session_id = ?",
                                  (session_id,)).fetchone()[0]
