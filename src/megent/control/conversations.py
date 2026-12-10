"""每件事一个对话（设计说明 2026-11-14-megent-conversations-design.md；附录 E.2）。"""
from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from datetime import datetime, timezone

from megent.db import now_iso, transaction
from megent.harness.limits import CONV_ENDED_DAYS
from megent.harness.status import card_waiting_text
from megent.i18n import t
from megent.personas import DEFAULT_PERSONA, PersonaStore
from megent.tasks.store import TERMINAL, Origin, Task, TaskStore

SCHEDULE_TITLE_CHARS = 30
_MAX_CHAIN_DEPTH = 50
# 成对话的定时任务：点了确认才生效（还在等确认的 pending、不要的 declined、过期的 expired、
# 改动提议 merged/superseded 都不算）；deleted、finished 照样列出，按结束处理
CONVERSATION_SCHEDULE_STATUSES = ("active", "paused", "deleted", "finished")

# 综合对话的几种项（chat.list 和对话列表共用）：
# 它说的：没有任务编号（或编号不是任务），也不是定时任务、也不是"复制我"（cm_…）
NOT_A_TASK = "(task_id IS NULL OR task_id NOT IN (SELECT id FROM tasks))"
GENERAL_OUTGOING = f"{NOT_A_TASK} AND schedule_id IS NULL AND (task_id IS NULL OR task_id NOT LIKE 'cm_%')"
# 带时间的话先记进 review 会话（看是不是定时任务）；不是定时任务时交给一件事，那件事自己又记了一遍
# （新事、接着做的事记成条目，正在做的事进收件箱）。这时 review 里那条不再单独显示，不然主聊天里出现两遍。
COPIED_TO_TASK = (
    "EXISTS (SELECT 1 FROM routed_ops ro"
    " JOIN route_log r ON r.channel = ro.channel AND r.external_id = ro.external_id"
    " LEFT JOIN route_inputs i ON i.route_id = r.id"
    " WHERE ro.entry_id = e.id"
    " AND (r.inbox_id IS NOT NULL OR json_extract(i.data, '$.first_entry') IS NOT NULL))"
)
# 你说的：entries e JOIN sessions s LEFT JOIN tasks t ON t.session_id = s.id；不在任何任务或"复制我"会话里，
# 也不是已经交给某件事、由那件事记下的那条
GENERAL_ENTRY = f"t.id IS NULL AND s.kind NOT IN ('task', 'copy_me') AND NOT {COPIED_TO_TASK}"
# 归属行：客户端在综合里说、已经归到一件事（不含任务页面里说的、"新对话"按钮开的）
ROUTED_LINE = "channel = 'client' AND route NOT IN ('page', 'button') AND task_id IS NOT NULL"


def standalone_roots(conn: sqlite3.Connection) -> set[str]:
    """点了"＋ 新对话"开出来的事（route_log 里 route='button'），以及别的人格的事（主聊天只属于你自己）。
    只有它们单独成对话；在主聊天、飞书里开的事都留在主聊天（JC 2026-11-25）。"""
    return {r[0] for r in conn.execute(
        "SELECT task_id FROM route_log WHERE route = 'button' AND task_id IS NOT NULL"
        " UNION SELECT id FROM tasks WHERE persona_id != ?", (DEFAULT_PERSONA,))}


def _resolve(lookup: Callable[[str], tuple[str | None, str | None] | None], task_id: str,
             standalone: set[str]) -> str:
    """lookup(编号) → (schedule_id, follows_task)，不是任务时 None。"""
    row = lookup(task_id)
    if row is None:
        return "general"
    root, (schedule_id, parent) = task_id, row
    seen = {task_id}
    for _ in range(_MAX_CHAIN_DEPTH):
        if not parent or parent in seen:
            break
        up = lookup(parent)
        if up is None:
            break
        seen.add(parent)
        root, (schedule_id, parent) = parent, up
    if schedule_id:
        return f"s:{schedule_id}"
    return f"t:{root}" if root in standalone else "general"


def conversation_of(conn: sqlite3.Connection, task_id: str | None) -> str:
    """None → 'general'；'cm_…' → 'copyme:<人格编号>'；否则顺着 follows_task 往上找最早那件（最多 50 层，防环）：
    它有 schedule_id → 's:<schedule_id>'；它是点"＋ 新对话"开的 → 't:<最早那件编号>'；否则 'general'。
    其他非任务编号（如复核会话 rv_main）→ 'general'。"""
    if task_id is None:
        return "general"
    if task_id.startswith("cm_"):
        row = conn.execute("SELECT persona_id FROM copyme_sessions WHERE owner=?", (task_id,)).fetchone()
        return f"copyme:{row[0] if row else DEFAULT_PERSONA}"

    def lookup(tid: str) -> tuple[str | None, str | None] | None:
        return conn.execute("SELECT schedule_id, follows_task FROM tasks WHERE id=?", (tid,)).fetchone()

    return _resolve(lookup, task_id, standalone_roots(conn))


def copied_to_task(conn: sqlite3.Connection, entry_id: int) -> bool:
    """这条"你说的"已经交给一件事、由那件事自己记下了（见 COPIED_TO_TASK）。"""
    return conn.execute(f"SELECT 1 FROM entries e WHERE e.id = ? AND {COPIED_TO_TASK}", (entry_id,)).fetchone() is not None


def with_conversation(conn: sqlite3.Connection, item: dict) -> dict:
    """给 ChatItem 补上 conversation 字段。"""
    if item.get("kind") == "routed":
        return {**item, "conversation": "general"}
    task_id = item.get("task_id")
    if task_id:
        conv = conversation_of(conn, task_id)
    elif item.get("who") == "it" and isinstance(item.get("id"), int):
        row = conn.execute("SELECT schedule_id FROM outgoing WHERE id=?", (item["id"],)).fetchone()
        conv = f"s:{row[0]}" if row and row[0] else "general"
    else:
        conv = "general"
    return {**item, "conversation": conv}


def routed_item(conn: sqlite3.Connection, route_id: int) -> dict | None:
    """综合里说的话归到某件事后，在综合时间线上显示的一行（kind = 'routed'）。
    new：这句话开了新的一件事（模型判断的 new、"是哪件事"卡里点了新的、挪到新的、原来那件已取消）；
    接着做的新事算同一件事，不算 new。"""
    row = conn.execute(
        "SELECT r.id, r.route, r.task_id, r.at, t.title, t.origin, json_extract(i.data, '$.first_entry') "
        "FROM route_log r LEFT JOIN tasks t ON t.id = r.task_id "
        "LEFT JOIN route_inputs i ON i.route_id = r.id "
        "WHERE r.id=? AND r.channel='client' AND r.route NOT IN ('page', 'button') AND r.task_id IS NOT NULL",
        (route_id,),
    ).fetchone()
    if row is None:
        return None
    rid, route, task_id, at, title, origin, first_entry = row
    if conversation_of(conn, task_id) == "general":
        return None   # 那件事就在主聊天里，不需要"已归到"这一行（chat.list 也不列）
    return {
        "id": f"route:{rid}",
        "kind": "routed",
        "conversation": "general",
        "task_id": task_id,
        "title": title or "",
        "new": route == "new" or (first_entry is not None and origin != Origin.FOLLOWUP.value),
        "created_at": at,
    }


def _within_days(ts: str | None, now: float, days: int) -> bool:
    if not ts:
        return True
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return True
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp() >= now - days * 86400


def _max_ts(*values: str | None) -> str | None:
    present = [v for v in values if v]
    return max(present) if present else None


class Conversations:
    def __init__(
        self,
        conn: sqlite3.Connection,
        tasks: TaskStore,
        waiting_text: Callable[[sqlite3.Connection, Task], str | None],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn = conn
        self.tasks = tasks
        self.waiting_text = waiting_text
        self.clock = clock

    def _groups(self) -> tuple[dict[str, list[str]], dict[str, tuple[str | None, str | None]]]:
        """对话编号 → 这串任务的编号（按建立先后）。一次读出全部任务的链接，在内存里归组。
        另外返回 编号 → (schedule_id, follows_task)。"""
        rows = self.conn.execute(
            "SELECT id, schedule_id, follows_task FROM tasks ORDER BY created_at, rowid").fetchall()
        links = {r[0]: (r[1], r[2]) for r in rows}
        standalone = standalone_roots(self.conn)
        groups: dict[str, list[str]] = {}
        for tid, _, _ in rows:
            groups.setdefault(_resolve(links.get, tid, standalone), []).append(tid)
        return groups, links

    def task_ids_of(self, conv_id: str) -> list[str]:
        return self._groups()[0].get(conv_id, [])

    def _last_at_for(self, tids: list[str], schedule_id: str | None = None) -> str | None:
        candidates: list[str | None] = []
        if tids:
            tph = ",".join("?" * len(tids))
            candidates.append(self.conn.execute(
                f"SELECT MAX(created_at) FROM outgoing WHERE kind != 'card_update' AND task_id IN ({tph})",
                tids,
            ).fetchone()[0])
            candidates.append(self.conn.execute(
                f"SELECT MAX(e.created_at) FROM entries e JOIN tasks t ON t.session_id = e.session_id"
                f" WHERE e.kind = 'user_message' AND t.id IN ({tph})",
                tids,
            ).fetchone()[0])
            candidates.append(self.conn.execute(
                f"SELECT MAX(created_at) FROM task_inbox WHERE status = 'unread' AND task_id IN ({tph})",
                tids,
            ).fetchone()[0])
        if schedule_id is not None:
            candidates.append(self.conn.execute(
                "SELECT MAX(created_at) FROM outgoing WHERE kind != 'card_update' AND schedule_id = ?",
                (schedule_id,),
            ).fetchone()[0])
        return _max_ts(*candidates)

    def _general_row(self, tids: list[str]) -> dict:
        card = self.conn.execute(
            f"SELECT prompt FROM cards WHERE status='open' AND {NOT_A_TASK} ORDER BY created_at, rowid LIMIT 1"
        ).fetchone()
        waiting = card_waiting_text(json.loads(card[0])) if card is not None else None
        # 主聊天里开的事也在主聊天里等你
        if waiting is None and tids:
            terminal = tuple(st.value for st in TERMINAL)
            open_ids = {r[0] for r in self.conn.execute(
                f"SELECT id FROM tasks WHERE state NOT IN ({','.join('?' * len(terminal))})", terminal)}
            for tid in reversed(tids):
                if tid in open_ids:
                    waiting = self.waiting_text(self.conn, self.tasks.get(tid))
                    if waiting is not None:
                        break
        out_at = self.conn.execute(
            f"SELECT MAX(created_at) FROM outgoing WHERE kind != 'card_update' AND {GENERAL_OUTGOING}"
        ).fetchone()[0]
        you_at = self.conn.execute(
            "SELECT MAX(e.created_at) FROM entries e JOIN sessions s ON s.id = e.session_id "
            f"LEFT JOIN tasks t ON t.session_id = s.id WHERE e.kind = 'user_message' AND {GENERAL_ENTRY}"
        ).fetchone()[0]
        route_at = self.conn.execute(
            f"SELECT MAX(at) FROM route_log WHERE {ROUTED_LINE}"
        ).fetchone()[0]
        return {
            "id": "general",
            "kind": "general",
            "title": None,
            "state_text": None,
            "waiting": waiting,
            "drawer": None,
            "last_at": _max_ts(out_at, you_at, route_at, self._last_at_for(tids)),
            "ended": False,
            "task_ids": tids,
            "latest_task": None,
            "latest_run": None,
            "persona_id": None,
        }

    # ---- 从列表里删掉（归档）----

    def groups(self) -> dict[str, list[str]]:
        return self._groups()[0]

    def hidden_ids(self) -> list[str]:
        return list(self._hidden())

    def _hidden(self) -> dict[str, str]:
        return dict(self.conn.execute("SELECT conv_id, hidden_at FROM hidden_conversations").fetchall())

    def _rows_by_id(self) -> dict[str, dict]:
        return {r["id"]: r for r in self._all_rows()}

    def deletable(self, conv_ids: list[str]) -> tuple[list[dict], list[str]]:
        """能删的对话行，以及删之前要先停下的事。主聊天、复制我、还会到点运行的定时任务不能删。"""
        rows = self._rows_by_id()
        picked: list[dict] = []
        for cid in conv_ids:
            row = rows.get(cid)
            if row is None or row["kind"] not in ("task", "schedule"):
                raise ValueError("conv.err.not_deletable")
            if row["kind"] == "schedule":
                status = self.conn.execute("SELECT status FROM schedules WHERE id=?", (cid[2:],)).fetchone()
                if status is None or status[0] not in ("deleted", "finished"):
                    raise ValueError("conv.err.schedule_active")
            picked.append(row)
        running = [tid for row in picked for tid in row["task_ids"]
                   if self.tasks.get(tid).state not in TERMINAL]
        return picked, running

    def hide(self, rows: list[dict]) -> None:
        at = now_iso()
        with transaction(self.conn):
            for row in rows:
                self.conn.execute(
                    "INSERT INTO hidden_conversations (conv_id, kind, title, hidden_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(conv_id) DO UPDATE SET title=excluded.title, hidden_at=excluded.hidden_at",
                    (row["id"], row["kind"], row["title"] or "", at))

    def deleted(self) -> list[dict]:
        rows = self._rows_by_id()
        out = []
        for cid, kind, title, at in self.conn.execute(
                "SELECT conv_id, kind, title, hidden_at FROM hidden_conversations ORDER BY hidden_at DESC"):
            row = rows.get(cid)
            out.append({"id": cid, "kind": kind, "title": (row or {}).get("title") or title,
                        "deleted_at": at, "last_at": (row or {}).get("last_at")})
        return out

    def restore(self, conv_id: str) -> bool:
        with transaction(self.conn):
            return self.conn.execute("DELETE FROM hidden_conversations WHERE conv_id=?", (conv_id,)).rowcount > 0

    def list(self) -> list[dict]:
        hidden = self._hidden()
        rows = []
        woke = []
        for row in self._all_rows():
            at = hidden.get(row["id"])
            if at is not None:
                if not row["last_at"] or row["last_at"] <= at:
                    continue
                woke.append(row["id"])          # new activity after it was deleted: show it again
            rows.append(row)
        if woke:
            with transaction(self.conn):
                self.conn.executemany("DELETE FROM hidden_conversations WHERE conv_id=?", [(c,) for c in woke])
        return rows

    def _all_rows(self) -> list[dict]:
        now = self.clock()
        ps = PersonaStore(self.conn)
        groups, links = self._groups()
        rows: list[tuple[dict, str]] = []

        # 1. 每件事的对话
        for conv_id, tids in groups.items():
            if not conv_id.startswith("t:"):
                continue
            first, latest = self.tasks.get(tids[0]), self.tasks.get(tids[-1])
            waiting = self.waiting_text(self.conn, latest)
            ended = latest.state in TERMINAL
            last_at = self._last_at_for(tids)
            updated_at = self.conn.execute("SELECT updated_at FROM tasks WHERE id=?", (latest.id,)).fetchone()[0]
            activity_at = last_at or updated_at or latest.created_at
            if ended and waiting is None and not _within_days(activity_at, now, CONV_ENDED_DAYS):
                continue
            rows.append(({
                "id": conv_id,
                "kind": "task",
                "title": ps.display_title(first.persona_id, first.title),
                "state_text": t(f"task.status.{latest.state.value}"),
                "waiting": waiting,
                "drawer": str(latest.drawer),
                "last_at": last_at,
                "ended": ended,
                "task_ids": tids,
                "latest_task": latest.id,
                "latest_run": None,
                "persona_id": first.persona_id,
            }, activity_at))

        # 2. 定时任务的对话
        ph = ",".join("?" * len(CONVERSATION_SCHEDULE_STATUSES))
        sched_rows = self.conn.execute(
            f"SELECT id, drawer, task_text, status, created_at, updated_at FROM schedules "
            f"WHERE replaces IS NULL AND status IN ({ph}) ORDER BY created_at, rowid",
            CONVERSATION_SCHEDULE_STATUSES,
        ).fetchall()
        for sid, drawer, task_text, status, created_at, updated_at in sched_rows:
            conv_id = f"s:{sid}"
            tids = groups.get(conv_id, [])
            latest = self.tasks.get(tids[-1]) if tids else None
            runs = [tid for tid in tids if links[tid][0] == sid]
            latest_run = runs[-1] if runs else None
            waiting = self.waiting_text(self.conn, latest) if latest is not None else None
            ended = status in ("deleted", "finished") and (latest is None or latest.state in TERMINAL)
            last_at = self._last_at_for(tids, schedule_id=sid)
            activity_at = last_at or updated_at or created_at or ""
            if ended and waiting is None and not _within_days(activity_at, now, CONV_ENDED_DAYS):
                continue
            title = " ".join(task_text.splitlines()).strip()[:SCHEDULE_TITLE_CHARS]
            rows.append(({
                "id": conv_id,
                "kind": "schedule",
                "title": title,
                "state_text": t(f"task.status.{latest.state.value}") if latest is not None else None,
                "waiting": waiting,
                "drawer": drawer,
                "last_at": last_at,
                "ended": ended,
                "task_ids": tids,
                "latest_task": latest.id if latest is not None else None,
                "latest_run": latest_run,
                "persona_id": DEFAULT_PERSONA,
            }, activity_at))

        rows.sort(key=lambda item: (item[0]["last_at"] is not None, item[0]["last_at"] or "", item[1]), reverse=True)
        rows.sort(key=lambda item: 0 if item[0]["waiting"] is not None else (2 if item[0]["ended"] else 1))
        return [row for row, _ in rows] + [self._general_row(groups.get("general", []))]
