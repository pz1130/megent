"""The Note tool exposes only operations allowed inside the active task's drawer."""
from __future__ import annotations

from agentscope.message import ToolResultState

from megent.notes.store import NoteRefused, NoteStore
from megent.tasks.store import Lease, TaskConfig, schedule_of
from megent.tools.service_tools import ToolOutcome, ToolResult


class NoteTool:
    def __init__(self, store: NoteStore) -> None:
        self.store = store

    def _topic(self, task_id: str) -> str | None:
        if not (schedule_id := schedule_of(self.store.conn, task_id)):
            return None
        if not self.store.conn.execute("SELECT 1 FROM sqlite_master WHERE name='schedules'").fetchone():
            return None
        row = self.store.conn.execute("SELECT text FROM schedules WHERE id=?", (schedule_id,)).fetchone()
        return row[0][:20] if row is not None else None

    async def __call__(self, lease: Lease, cfg: TaskConfig, args: dict, record_id: int | None) -> ToolOutcome:
        return ToolOutcome("", run_in_txn=lambda: self._apply(lease.task_id, cfg.drawer, args))

    def _apply(self, task_id: str, drawer: str, args: dict) -> ToolResult:
        action = args["action"]
        try:
            if action not in {"write", "update", "void"}:
                raise NoteRefused("不支持这个笔记操作。")
            if action == "write":
                topic = args.get("topic") or self._topic(task_id)
                if not topic or "content" not in args or "basis" not in args:
                    raise NoteRefused("写笔记要提供 topic、content 和 basis。")
                note = self.store.write(task_id, drawer, topic, args["content"], args["basis"])
                note_id = note.id
            else:
                if not (note_id := args.get("note_id")):
                    raise NoteRefused("修改或作废要写 note_id。")
                if action == "void":
                    self.store.void(note_id, task_id)
                else:
                    updates = {key: args[key] for key in ("topic", "content", "basis") if key in args}
                    if not updates:
                        raise NoteRefused("要提供至少一项要修改的内容。")
                    self.store.update(task_id, note_id, **updates)
        except NoteRefused as exc:
            return ToolResult(exc.reason, ToolResultState.ERROR)
        return ToolResult(f"记下了笔记 {note_id}。")
