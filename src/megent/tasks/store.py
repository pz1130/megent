"""任务状态机、执行代次、租约（第 7.2 节）。"""
from __future__ import annotations

import json
import secrets
import sqlite3
import time
import uuid
from collections.abc import Collection
from dataclasses import dataclass, field
from enum import StrEnum

from megent.db import now_iso, transaction
from megent.drawers import Drawer
from megent.personas import DEFAULT_PERSONA
from megent.secrets.redact import Redactor


class Origin(StrEnum):
    USER = "user"
    SCHEDULED = "scheduled"
    FOLLOWUP = "followup"


class TaskState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_ANSWER = "waiting_answer"
    WAITING_APPROVAL = "waiting_approval"
    PAUSED = "paused"
    VERIFYING = "verifying"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


S = TaskState
TERMINAL = {S.DONE, S.FAILED, S.CANCELLED}
_END = {S.FAILED, S.CANCELLED}   # 任何没结束的状态都能转这两个；只有 RUNNING 能转 DONE
LEGAL: dict[TaskState, set[TaskState]] = {
    S.QUEUED: {S.RUNNING, S.PAUSED} | _END,
    S.RUNNING: {S.WAITING_ANSWER, S.WAITING_APPROVAL, S.PAUSED, S.VERIFYING, S.DONE, S.QUEUED} | _END,
    S.WAITING_ANSWER: {S.RUNNING, S.PAUSED, S.QUEUED} | _END,
    S.WAITING_APPROVAL: {S.RUNNING, S.PAUSED} | _END,
    S.PAUSED: {S.RUNNING, S.QUEUED, S.WAITING_ANSWER} | _END,
    S.VERIFYING: {S.RUNNING, S.PAUSED, S.QUEUED} | _END,
    S.DONE: set(), S.FAILED: set(), S.CANCELLED: set(),
}


class IllegalTransition(Exception):
    pass


class StaleLease(Exception):
    pass


@dataclass(frozen=True)
class Task:
    id: str
    session_id: str
    title: str
    state: TaskState
    state_reason: str | None
    generation: int
    origin_channel: str
    inbound_sent_at: float | None
    created_at: str
    drawer: Drawer
    drawer_basis: str
    project: str | None
    origin: Origin = Origin.USER
    schedule_id: str | None = None
    follows_task: str | None = None
    paused_from: TaskState | None = None
    pause_by: str | None = None
    pause_reason: str | None = None
    resume_priority: int = 0
    caps: dict = field(default_factory=dict)
    prompt_version: str = "stage0-1"
    delivered_at: str | None = None
    nudged: int = 0
    stuck_after: int = 0
    work_model: str | None = None
    persona_id: str = DEFAULT_PERSONA
    mode: str = "normal"
    thinking: str = "on"
    effort: str = "medium"
    memory_search: str = "auto"
    chosen_provider: str | None = None
    chosen_model: str | None = None


@dataclass(frozen=True)
class TaskConfig:
    session_id: str
    slot: str
    prompt_version: str
    open_groups: list[str]
    drawer: Drawer
    project: str | None
    persona_id: str = DEFAULT_PERSONA
    mode: str = "normal"
    thinking: str = "on"
    effort: str = "medium"
    memory_search: str = "auto"
    chosen_provider: str | None = None
    chosen_model: str | None = None


@dataclass(frozen=True)
class Lease:
    task_id: str
    generation: int
    token: str


TASK_MODES = ("normal", "fast")      # fast：极速模式（任务创建时定下，之后不变）
TASK_THINKING = ("on", "off")
TASK_EFFORTS = ("low", "medium", "high")
TASK_MEMORY_SEARCHES = ("auto", "on", "off")


def new_task_id() -> str:
    return "t_" + uuid.uuid4().hex[:12]


_COLS = ("id, session_id, title, state, state_reason, generation, origin_channel, inbound_sent_at, "
         "created_at, drawer, drawer_basis, project, origin, schedule_id, follows_task, paused_from, "
         "pause_by, pause_reason, resume_priority, caps, prompt_version, delivered_at, nudged, "
         "stuck_after, work_model, persona_id, mode, thinking, effort, memory_search, chosen_provider, chosen_model")


def _row(r: tuple) -> Task:
    return Task(id=r[0], session_id=r[1], title=r[2], state=TaskState(r[3]), state_reason=r[4],
                generation=r[5], origin_channel=r[6], inbound_sent_at=r[7], created_at=r[8],
                drawer=Drawer.parse(r[9]), drawer_basis=r[10], project=r[11],
                origin=Origin(r[12]), schedule_id=r[13], follows_task=r[14],
                paused_from=TaskState(r[15]) if r[15] else None, pause_by=r[16], pause_reason=r[17],
                resume_priority=r[18], caps=json.loads(r[19]), prompt_version=r[20],
                delivered_at=r[21], nudged=r[22], stuck_after=r[23], work_model=r[24], persona_id=r[25],
                mode=r[26], thinking=r[27], effort=r[28], memory_search=r[29],
                chosen_provider=r[30], chosen_model=r[31])


def schedule_of(conn: sqlite3.Connection, task_id: str) -> str | None:
    """任务属于哪个定时任务：自己的 schedule_id，否则顺着 follows_task 往上找（最多 50 层）。"""
    cur: str | None = task_id
    for _ in range(50):
        if cur is None:
            return None
        r = conn.execute("SELECT schedule_id, follows_task FROM tasks WHERE id=?", (cur,)).fetchone()
        if r is None:
            return None
        if r[0]:
            return r[0]
        cur = r[1]
    return None


class TaskStore:
    def __init__(self, conn: sqlite3.Connection, redactor: Redactor | None = None):
        self.conn = conn          # record_stop 要在同一个连接上开事务（Task 21）
        self._redactor = redactor or Redactor()

    def create(self, session_id: str, title: str, origin_channel: str,
               inbound_sent_at: float | None = None, task_id: str | None = None, *,
               drawer: Drawer = Drawer.PERSONAL, drawer_basis: str = "default",
               project: str | None = None, open_groups: list[str] | None = None,
               prompt_version: str | None = None, origin: Origin = Origin.USER,
               schedule_id: str | None = None, follows_task: str | None = None,
               caps: dict | None = None, persona_id: str = DEFAULT_PERSONA, mode: str = "normal",
               thinking: str = "on", effort: str = "medium", memory_search: str = "auto",
               chosen_provider: str | None = None, chosen_model: str | None = None) -> Task:
        if mode not in TASK_MODES:
            raise ValueError(f"unknown task mode: {mode}")
        if thinking not in TASK_THINKING:
            raise ValueError(f"unknown task thinking: {thinking}")
        if effort not in TASK_EFFORTS:
            raise ValueError(f"unknown task effort: {effort}")
        if memory_search not in TASK_MEMORY_SEARCHES:
            raise ValueError(f"unknown task memory_search: {memory_search}")
        tid = task_id or new_task_id()
        now = now_iso()
        cols = ["id", "session_id", "title", "state", "origin_channel", "inbound_sent_at",
                "created_at", "updated_at", "drawer", "drawer_basis", "project"]
        vals: list = [tid, session_id, self._redactor.redact(title).text, S.QUEUED.value,
                      origin_channel, inbound_sent_at, now, now, str(drawer), drawer_basis, project]
        if (chosen_provider is None) != (chosen_model is None):
            chosen_provider = chosen_model = None          # 只给一半的不算选了
        cols += ["origin", "schedule_id", "follows_task", "caps", "persona_id", "mode",
                 "thinking", "effort", "memory_search", "chosen_provider", "chosen_model"]
        vals += [str(origin), schedule_id, follows_task, json.dumps(caps or {}), persona_id, mode,
                 thinking, effort, memory_search, chosen_provider, chosen_model]
        # open_groups、prompt_version 为 None 时不写，用表的默认值（Task 11、16 会传具体值）
        if open_groups is not None:
            cols.append("open_groups")
            vals.append(json.dumps(open_groups))
        if prompt_version is not None:
            cols.append("prompt_version")
            vals.append(prompt_version)
        placeholders = ",".join("?" * len(cols))
        with transaction(self.conn):
            self.conn.execute(
                f"INSERT INTO tasks ({', '.join(cols)}) VALUES ({placeholders})", vals)
        return self.get(tid)

    def get(self, task_id: str) -> Task:
        r = self.conn.execute(f"SELECT {_COLS} FROM tasks WHERE id=?", (task_id,)).fetchone()
        if r is None:
            raise KeyError(task_id)
        return _row(r)

    def transition(self, task_id: str, to: TaskState, reason: str) -> None:
        with transaction(self.conn):
            r = self.conn.execute("SELECT state FROM tasks WHERE id=?", (task_id,)).fetchone()
            if r is None:
                raise KeyError(task_id)
            cur = TaskState(r[0])
            if to not in LEGAL[cur]:
                raise IllegalTransition(f"{cur.value} -> {to.value}")
            now = now_iso()
            self.conn.execute("UPDATE tasks SET state=?, state_reason=?, updated_at=? WHERE id=?",
                              (to.value, reason, now, task_id))
            self.conn.execute(
                "INSERT INTO task_events (task_id, from_state, to_state, reason, at) VALUES (?,?,?,?,?)",
                (task_id, cur.value, to.value, reason, now))

    def issue_lease(self, task_id: str) -> Lease:
        with transaction(self.conn):
            r = self.conn.execute("SELECT generation FROM tasks WHERE id=?", (task_id,)).fetchone()
            if r is None:
                raise KeyError(task_id)
            gen, token = r[0] + 1, secrets.token_urlsafe(24)
            self.conn.execute("UPDATE tasks SET generation=?, lease_token=?, updated_at=? WHERE id=?",
                              (gen, token, now_iso(), task_id))
        return Lease(task_id, gen, token)

    def validate(self, lease: Lease) -> None:
        r = self.conn.execute("SELECT generation, lease_token, state FROM tasks WHERE id=?",
                              (lease.task_id,)).fetchone()
        if (r is None or r[1] is None or r[0] != lease.generation
                or not secrets.compare_digest(r[1], lease.token)
                or TaskState(r[2]) in TERMINAL):
            raise StaleLease(lease.task_id)

    def invalidate(self, task_id: str) -> None:
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE tasks SET generation=generation+1, lease_token=NULL, updated_at=? WHERE id=?",
                (now_iso(), task_id))

    def _event(self, task_id: str, frm: str, to: str, reason: str, now: str) -> None:
        self.conn.execute(
            "INSERT INTO task_events (task_id, from_state, to_state, reason, at) VALUES (?,?,?,?,?)",
            (task_id, frm, to, reason, now))

    def pause(self, task_id: str, by: str, reason: str) -> bool:
        with transaction(self.conn):
            r = self.conn.execute("SELECT state, pause_by FROM tasks WHERE id=?", (task_id,)).fetchone()
            if r is None:
                raise KeyError(task_id)
            cur = TaskState(r[0])
            now = now_iso()
            if cur is S.PAUSED:
                if by == "user" and r[1] == "system":
                    self.conn.execute(
                        "UPDATE tasks SET pause_by=?, pause_reason=?, updated_at=? WHERE id=?",
                        (by, reason, now, task_id))
                    return True
                return False
            if cur in TERMINAL:
                return False
            self.conn.execute(
                "UPDATE tasks SET state=?, state_reason=?, paused_from=?, pause_by=?, pause_reason=?, "
                "updated_at=? WHERE id=?",
                (S.PAUSED.value, reason, cur.value, by, reason, now, task_id))
            self._event(task_id, cur.value, S.PAUSED.value, reason, now)
            return True

    def unpause(self, task_id: str) -> TaskState | None:
        with transaction(self.conn):
            r = self.conn.execute("SELECT state, paused_from FROM tasks WHERE id=?", (task_id,)).fetchone()
            if r is None:
                raise KeyError(task_id)
            if TaskState(r[0]) is not S.PAUSED:
                return None
            to = S.WAITING_ANSWER if r[1] == S.WAITING_ANSWER.value else S.QUEUED
            now = now_iso()
            prio = ", resume_priority=2" if to is S.QUEUED else ""
            self.conn.execute(
                f"UPDATE tasks SET state=?, state_reason=?, paused_from=NULL, pause_by=NULL, "
                f"pause_reason=NULL, updated_at=?{prio} WHERE id=?",
                (to.value, "unpause", now, task_id))
            self._event(task_id, S.PAUSED.value, to.value, "unpause", now)
            return to

    def park(self, task_id: str, to: TaskState, reason: str) -> None:
        with transaction(self.conn):
            r = self.conn.execute("SELECT state FROM tasks WHERE id=?", (task_id,)).fetchone()
            if r is None:
                raise KeyError(task_id)
            if TaskState(r[0]) is not S.RUNNING or to not in (S.QUEUED, S.WAITING_ANSWER):
                raise IllegalTransition(f"{r[0]} -> {to.value}")
            now = now_iso()
            self.conn.execute(
                "UPDATE tasks SET state=?, state_reason=?, generation=generation+1, lease_token=NULL, "
                "updated_at=? WHERE id=?", (to.value, reason, now, task_id))
            self._event(task_id, S.RUNNING.value, to.value, reason, now)

    def set_priority(self, task_id: str, value: int) -> None:
        with transaction(self.conn):
            self.conn.execute("UPDATE tasks SET resume_priority=?, updated_at=? WHERE id=?",
                              (value, now_iso(), task_id))

    def set_caps(self, task_id: str, caps: dict) -> None:
        with transaction(self.conn):
            self.conn.execute("UPDATE tasks SET caps=?, updated_at=? WHERE id=?",
                              (json.dumps(caps), now_iso(), task_id))

    def mark_delivered(self, task_id: str) -> None:
        with transaction(self.conn):
            self.conn.execute("UPDATE tasks SET delivered_at=?, updated_at=? WHERE id=?",
                              (now_iso(), now_iso(), task_id))

    def queued(self) -> list[Task]:
        return [_row(r) for r in self.conn.execute(
            f"SELECT {_COLS} FROM tasks WHERE state=? "
            "ORDER BY resume_priority DESC, (origin='scheduled'), created_at, rowid", (S.QUEUED.value,))]

    def paused(self) -> list[Task]:
        return self._by_states([S.PAUSED])

    def find_by_name(self, fragment: str, *, with_open_actions: bool = False) -> list[Task]:
        frag = fragment.strip().lower()
        found = [t for t in self.active() if frag in t.title.lower()]
        if not with_open_actions or not frag:
            return found
        active_ids = {t.id for t in found}
        rows = self.conn.execute(
            f"SELECT {_COLS} FROM tasks WHERE state = ? AND EXISTS ("
            "  SELECT 1 FROM approvals ap JOIN actions a ON a.id = ap.action_id"
            "  WHERE a.task_id = tasks.id AND ap.status IN ('pending', 'approved')"
            ") ORDER BY created_at, rowid",
            (S.DONE.value,),
        ).fetchall()
        return [*found, *(_row(r) for r in rows if r[0] not in active_ids and frag in r[2].lower())]

    def start_run(self, task_id: str, generation: int, lane: str) -> int:
        now = time.time()
        with transaction(self.conn):
            cur = self.conn.execute(
                "INSERT INTO task_runs (task_id, generation, lane, started_at, last_seen_at) "
                "VALUES (?,?,?,?,?)", (task_id, generation, lane, now, now))
        return cur.lastrowid

    def touch_run(self, run_id: int) -> None:
        with transaction(self.conn):
            self.conn.execute("UPDATE task_runs SET last_seen_at=? WHERE id=?", (time.time(), run_id))

    def end_run(self, run_id: int, reason: str) -> None:
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE task_runs SET ended_at=?, end_reason=? WHERE id=? AND ended_at IS NULL",
                (time.time(), reason, run_id))

    def has_open_run(self, task_id: str) -> bool:
        """这个任务还有没收尾的运行（agent 进程、容器、后台作业还没全停；end_run 是收尾的最后一步）。"""
        return self.conn.execute("SELECT 1 FROM task_runs WHERE task_id=? AND ended_at IS NULL LIMIT 1",
                                 (task_id,)).fetchone() is not None

    def run_seconds(self, task_id: str) -> float:
        now = time.time()
        r = self.conn.execute(
            "SELECT COALESCE(SUM(COALESCE(ended_at, ?) - started_at), 0) FROM task_runs WHERE task_id=?",
            (now, task_id)).fetchone()
        return float(r[0])

    def close_open_runs(self, reason: str, at_last_seen: bool) -> int:
        with transaction(self.conn):
            if at_last_seen:
                cur = self.conn.execute(
                    "UPDATE task_runs SET ended_at=COALESCE(last_seen_at, started_at), end_reason=? "
                    "WHERE ended_at IS NULL", (reason,))
            else:
                cur = self.conn.execute(
                    "UPDATE task_runs SET ended_at=?, end_reason=? WHERE ended_at IS NULL",
                    (time.time(), reason))
            return cur.rowcount

    def set_work_model(self, task_id: str, value: str | None) -> None:
        with transaction(self.conn):
            self.conn.execute("UPDATE tasks SET work_model=? WHERE id=? AND work_model IS NULL", (value, task_id))

    def _by_states(self, states: Collection[TaskState]) -> list[Task]:
        ph = ",".join("?" * len(states))
        return [_row(r) for r in self.conn.execute(
            f"SELECT {_COLS} FROM tasks WHERE state IN ({ph}) ORDER BY created_at, rowid",
            [s.value for s in states])]

    def active(self) -> list[Task]:
        return self._by_states([s for s in TaskState if s not in TERMINAL])

    def config(self, task_id: str) -> TaskConfig:
        r = self.conn.execute(
            "SELECT session_id, slot, prompt_version, open_groups, drawer, project, persona_id, mode,"
            " thinking, effort, memory_search, chosen_provider, chosen_model FROM tasks WHERE id=?",
            (task_id,)).fetchone()
        if r is None:
            raise KeyError(task_id)
        return TaskConfig(r[0], r[1], r[2], json.loads(r[3]), Drawer.parse(r[4]), r[5], r[6], r[7],
                          r[8], r[9], r[10], r[11], r[12])

    def set_final_text(self, task_id: str, text: str) -> None:
        with transaction(self.conn):
            self.conn.execute("UPDATE tasks SET final_text=?, updated_at=? WHERE id=?",
                              (self._redactor.redact(text).text, now_iso(), task_id))

    def final_text(self, task_id: str) -> str | None:
        r = self.conn.execute("SELECT final_text FROM tasks WHERE id=?", (task_id,)).fetchone()
        return r[0] if r else None

    def interrupted(self) -> list[Task]:
        return self._by_states([S.RUNNING, S.VERIFYING])
