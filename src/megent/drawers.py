"""两个抽屉：工作 / 个人（第 2.4 节，阶段 2.5 §5.9 改名）。

任务按它的抽屉只读本抽屉和 "both" 的记忆、本抽屉的历史和材料。抽屉由控制服务按任务定，
工具参数里没有抽屉这一项。resolve_task_drawer 从消息文本（和可选的来源抽屉）判断该归哪。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from collections.abc import Sequence
from enum import StrEnum

from megent.db import now_iso, transaction

class Drawer(StrEnum):
    WORK = "work"
    PERSONAL = "personal"
    BOTH = "both"

    @classmethod
    def parse(cls, value: str) -> "Drawer":
        if value == "bank":
            return cls.WORK
        return cls(value)


TASK_DRAWERS: tuple[Drawer, Drawer] = (Drawer.WORK, Drawer.PERSONAL)

WORK_MARKERS = ("【工作】", "[工作]", "工作的事", "[work]", "work:")
PERSONAL_MARKERS = ("【个人】", "[个人]", "个人的事", "[personal]", "personal:")


@dataclass(frozen=True)
class DrawerChoice:
    drawer: Drawer
    basis: str          # "said" | "source" | "default" | "default_noted"


def _has_marker(text: str, markers: tuple[str, ...]) -> bool:
    low = text.lower()
    return any(m.lower() in low for m in markers)


def _has_work_hint(text: str, words: Sequence[str]) -> bool:
    low = text.lower()
    return any(w.lower() in low for w in words)


def resolve_task_drawer(text: str, source_drawer: Drawer | None = None, *, work_words: Sequence[str] = ()) -> DrawerChoice:
    has_work = _has_marker(text, WORK_MARKERS)
    has_personal = _has_marker(text, PERSONAL_MARKERS)
    # 1. 明说的标记：只有一边 → 那一边，said
    if has_work and not has_personal:
        return DrawerChoice(Drawer.WORK, "said")
    if has_personal and not has_work:
        return DrawerChoice(Drawer.PERSONAL, "said")
    both_markers = has_work and has_personal   # 两边都标了：当作没说
    # 2. 没说、给了来源抽屉 → 它，source（注意：source 不写明）
    if not both_markers and source_drawer is not None:
        return DrawerChoice(source_drawer, "source")
    # 3. 都没有 → 个人；有工作相关词或两边标记都有 → default_noted，否则 default
    basis = "default_noted" if (both_markers or _has_work_hint(text, work_words)) else "default"
    return DrawerChoice(Drawer.PERSONAL, basis)


def visible_drawers(task_drawer: Drawer) -> tuple[str, str]:
    """任务能看见的两个抽屉值：本抽屉和 "both"。"""
    return (str(task_drawer), str(Drawer.BOTH))


def log_drawer_change(conn: sqlite3.Connection, object_type: str, object_id: str,
                      from_drawer: str, to_drawer: str, via: str) -> None:
    conn.execute(
        "INSERT INTO drawer_changes (object_type, object_id, from_drawer, to_drawer, via, at) "
        "VALUES (?,?,?,?,?,?)",
        (object_type, object_id, from_drawer, to_drawer, via, now_iso()))


def change_task_drawer(conn: sqlite3.Connection, task_id: str, to: Drawer, via: str) -> bool:
    """改任务抽屉。没变返回 False、不记日志；变了更新 tasks 并记一行 drawer_changes，返回 True。"""
    with transaction(conn):
        r = conn.execute("SELECT drawer, session_id FROM tasks WHERE id=?", (task_id,)).fetchone()
        if r is None:
            raise KeyError(task_id)
        current, session_id = r
        if current == str(to):
            return False
        from megent.habits.profile import drop_task_profiles
        from megent.notes.store import drop_session_note_recall
        drop_session_note_recall(conn, session_id)
        drop_task_profiles(conn, [task_id])
        conn.execute("UPDATE tasks SET drawer=?, drawer_basis='changed', updated_at=? WHERE id=?",
                     (str(to), now_iso(), task_id))
        log_drawer_change(conn, "task", task_id, current, str(to), via)
    return True
