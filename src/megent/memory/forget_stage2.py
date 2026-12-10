"""阶段 2 往"忘掉"里加的联动（第 8.11 节；Task 17 搭好，各功能接入自己的清理）。

stage2_drops(conn, paths) 返回 (entry_drops, any_drops, record_drops)，赋给 Forgetter 的同名属性。只用 conn、paths 就能造
（备份恢复时没有完整的服务）；造的时候不碰 paths，用到时才用。每个回调都在忘掉的那个事务里调，能重复调。
"""
from __future__ import annotations

import logging
import shutil
from collections.abc import Callable
from pathlib import Path

from megent.history.store import EntryKind
from megent.logs import log_event

log = logging.getLogger("megent.memory.forget_stage2")


def _tasks_started_by(conn, entry_ids: list[int]) -> list[str]:
    """删掉的编号里是某个任务会话第一条 USER_MESSAGE（派活的那句）的：那些任务。删除只打标记，行还在。"""
    ph = ",".join("?" * len(entry_ids))
    return [r[0] for r in conn.execute(
        "SELECT t.id FROM tasks t WHERE (SELECT MIN(e.id) FROM entries e WHERE e.session_id=t.session_id "
        f"AND e.kind=?) IN ({ph})", (str(EntryKind.USER_MESSAGE), *entry_ids))]


def stage2_drops(conn, paths) -> tuple[list[Callable[[list[int]], None]], list[Callable[[], None]],
                                       list[Callable[[str], None]]]:
    def drop_inbox_text(entry_ids: list[int]) -> None:
        # 插话读过以后原话还留在 task_inbox.text：对应的对话记录删了，这里的原话也清空（行留着，路由纠正还要用编号）
        ph = ",".join("?" * len(entry_ids))
        conn.execute(f"UPDATE task_inbox SET text='' WHERE text<>'' AND entry_id IN ({ph})", entry_ids)

    def drop_task_files(entry_ids: list[int]) -> None:
        from megent.harness.snapshots import FileSnapshots
        for task_id in _tasks_started_by(conn, entry_ids):
            FileSnapshots(conn, paths).drop_task(task_id)
            delivered = Path(paths.delivered_root) / task_id
            if delivered.is_dir() and not delivered.is_symlink():
                shutil.rmtree(delivered)
            log_event(log, "forget.task_files_dropped", task_id=task_id)

    def drop_task_summaries(entry_ids: list[int]) -> None:
        # 任务结束摘要（Task 20）：用到这些记录的摘要整行删掉，连同第 ② 层说明里的那一行；之后按剩下的记录重写
        from megent.harness.summary import drop_summaries_for_entries
        drop_summaries_for_entries(conn, entry_ids)

    def drop_layer2_record(record_id: str) -> None:
        # 开工时推进任务会话的第 ② 层 SYSTEM_NOTE（Task 19）：拿掉这条记忆、重写文字，重建上下文时不再带回模型
        from megent.memory.recall import drop_from_layer2
        drop_from_layer2(conn, "memory", record_id)

    def drop_work_notes(entry_ids: list[int]) -> None:
        from megent.harness.calls import ToolCallLog
        from megent.notes.store import NoteStore
        from megent.secrets.redact import Redactor
        NoteStore(conn, Redactor(), ToolCallLog(conn)).drop_for_entries(entry_ids)

    def drop_learning(entry_ids: list[int]) -> None:
        # 草稿比对（Task 26）：对话所在任务的草稿、发回文件的待办和未引用的副本一起删。
        from megent.mail.learn import drop_learning_for_tasks
        if entry_ids:
            placeholders = ",".join("?" for _ in entry_ids)
            tasks = [tid for tid, in conn.execute(
                f"SELECT DISTINCT t.id FROM tasks t JOIN entries e ON e.session_id=t.session_id "
                f"WHERE e.id IN ({placeholders})", entry_ids)]
            drop_learning_for_tasks(conn, paths, tasks)

    def drop_habit_evidence(entry_ids: list[int]) -> None:
        from megent.habits.observe import drop_for_entries
        drop_for_entries(conn, entry_ids)

    def drop_habit_record(record_id: str) -> None:
        from megent.habits.observe import drop_for_record
        drop_for_record(conn, record_id)

    def drop_background_samples() -> None:
        from megent.eval.bg_bench import drop_samples
        drop_samples(conn)

    def drop_exam_comparisons() -> None:
        from megent.exam.holdout import drop_comparison_samples
        drop_comparison_samples(conn)

    def drop_schedule_sources(entry_ids: list[int]) -> None:
        from megent.schedules.store import drop_for_entries
        copies = drop_for_entries(conn, entry_ids)
        if copies:
            drop_task_files(copies)
            drop_work_notes(copies)
            drop_learning(copies)
            drop_habit_evidence(copies)

    entry_drops: list[Callable[[list[int]], None]] = [
        drop_inbox_text, drop_task_files, drop_task_summaries, drop_work_notes, drop_learning, drop_habit_evidence,
        drop_schedule_sources,
    ]
    any_drops: list[Callable[[], None]] = [drop_background_samples, drop_exam_comparisons]
    record_drops: list[Callable[[str], None]] = [drop_layer2_record, drop_habit_record]
    return entry_drops, any_drops, record_drops
