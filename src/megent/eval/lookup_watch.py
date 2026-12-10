"""Measure independent lookups after changing the work model."""
from datetime import datetime, timezone
import time

from megent.db import transaction
from megent.harness.limits import LOOKUP_DROP_RATIO, LOOKUP_WINDOW

SEARCH_TOOLS = ("SearchMemory", "SearchHistory", "SearchMaterials")
_FINISHED = ("done", "failed")
_LEGACY = ("stage0-1", "stage1-1")


class LookupWatch:
    def __init__(self, conn, settings, clock=time.time):
        self.conn, self.settings, self.clock = conn, settings, clock

    def ratio(self, task_ids: list[str]) -> float | None:
        ids = tuple(dict.fromkeys(task_ids))
        if not ids:
            return None
        tasks = ",".join("?" for _ in ids)
        tools = ",".join("?" for _ in SEARCH_TOOLS)
        found, = self.conn.execute(
            f"SELECT count(DISTINCT task_id) FROM tool_calls WHERE task_id IN ({tasks}) "
            f"AND outcome='ok' AND tool IN ({tools})", (*ids, *SEARCH_TOOLS)).fetchone()
        return found / len(ids)

    def start(self, previous: str, model: str) -> int:
        started = datetime.fromtimestamp(self.clock(), timezone.utc).isoformat(timespec="milliseconds")
        with transaction(self.conn):
            watermark, = self.conn.execute("SELECT coalesce(max(rowid), 0) FROM tasks").fetchone()
            ids = [row[0] for row in self.conn.execute(
                "SELECT id FROM tasks WHERE state IN (?,?) AND prompt_version NOT IN (?,?) "
                "ORDER BY updated_at DESC, rowid DESC LIMIT ?", (*_FINISHED, *_LEGACY, LOOKUP_WINDOW))]
            self.conn.execute("UPDATE lookup_watch SET decided='unchanged' WHERE decided IS NULL")
            return self.conn.execute(
                "INSERT INTO lookup_watch(model,previous,started_at,baseline_ratio,started_task_rowid) VALUES (?,?,?,?,?)",
                (model, previous, started.replace("+00:00", "Z"), self.ratio(ids), watermark)).lastrowid

    def check(self) -> str | None:
        with transaction(self.conn):
            row = self.conn.execute(
                "SELECT id,model,started_at,baseline_ratio,started_task_rowid FROM lookup_watch "
                "WHERE decided IS NULL ORDER BY id DESC LIMIT 1").fetchone()
            if row is None:
                return None
            watch_id, model, started, baseline, watermark = row
            ids = [row[0] for row in self.conn.execute(
                "SELECT id FROM tasks WHERE state IN (?,?) AND prompt_version NOT IN (?,?) "
                "AND work_model=? AND created_at>=? AND rowid>? ORDER BY created_at, rowid LIMIT ?",
                (*_FINISHED, *_LEGACY, model, started, watermark, LOOKUP_WINDOW))]
            if len(ids) < LOOKUP_WINDOW:
                return None
            ratio = self.ratio(ids)
            decision = "unchanged"
            if baseline is not None and ratio < baseline * LOOKUP_DROP_RATIO:
                self.settings.set("prompts.lookup_first", True)
                decision = "lookup_first"
            self.conn.execute("UPDATE lookup_watch SET new_ratio=?,decided=? WHERE id=?",
                              (ratio, decision, watch_id))
            return decision

    def told_line(self, task_id: str) -> dict | None:
        with transaction(self.conn):
            row = self.conn.execute(
                "SELECT id,baseline_ratio,new_ratio FROM lookup_watch "
                "WHERE decided='lookup_first' AND told_in_delivery=0 ORDER BY id LIMIT 1").fetchone()
            if row is None:
                return None
            watch_id, old, new = row
            self.conn.execute("UPDATE lookup_watch SET told_in_delivery=1 WHERE id=?", (watch_id,))
            return {"text_key": "deliver.lookup_first", "params": {"new": f"{new:.0%}", "old": f"{old:.0%}"}}
