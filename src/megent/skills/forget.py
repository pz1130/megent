"""Invalidate the entire private draft when any of its sources changes."""
from __future__ import annotations

import shutil
from pathlib import Path

from megent.db import transaction
from megent.outbox import OutgoingKind


class SkillDraftGuard:
    def __init__(self, conn, paths):
        self.conn, self.paths = conn, paths
        self.notifier = None
        self._announcements = []

    def bind_notifier(self, notifier):
        self.notifier = notifier

    def _file(self, ref):
        if ref.startswith("delivered:"):
            base = self.paths.delivered_root
            path = base / ref.removeprefix("delivered:")
        elif ref.startswith("returned:"):
            sha = ref.removeprefix("returned:")
            row = self.conn.execute("SELECT orig_name FROM file_returns WHERE sha256=? LIMIT 1", (sha,)).fetchone()
            if not row:
                return None
            base = self.paths.returned_root
            path = base / sha[:2] / sha / row[0]
        elif ref.startswith("script:"):
            tid, _, rel = ref.removeprefix("script:").partition("/")
            base = self.paths.task_dirs(tid).work
            path = base / rel
        else:
            return None
        try:
            if not path.is_file() or not path.resolve().is_relative_to(base.resolve()):
                return None
            cur = path
            while cur != base:
                if cur.is_symlink() or cur == cur.parent:
                    return None
                cur = cur.parent
            return path
        except (ValueError, OSError):
            return None

    def stale(self, draft_id):
        for kind, ref, version in self.conn.execute("SELECT kind,ref,version FROM skill_draft_sources WHERE draft_id=?", (draft_id,)):
            if kind in {"record", "habit", "note"}:
                table = "work_notes" if kind == "note" else "memory_records"
                row = self.conn.execute(f"SELECT status,version FROM {table} WHERE id=?", (ref,)).fetchone()
                if row is None or row != ("active", version):
                    return True
            elif kind in {"task", "entry", "habit_obs"}:
                table = {"task": "tasks", "entry": "entries", "habit_obs": "habit_observations"}[kind]
                suffix = " AND deleted=0" if kind == "entry" else ""
                if not self.conn.execute(f"SELECT 1 FROM {table} WHERE id=?{suffix}", (ref,)).fetchone():
                    return True
            elif kind == "file":
                path = self._file(ref)
                try:
                    if path is None or (version is not None and path.stat().st_mtime_ns != version):
                        return True
                except OSError:
                    return True
            else:
                return True
        return False

    def drop(self, draft_id):
        row = self.conn.execute("SELECT name FROM skill_drafts WHERE id=?", (draft_id,)).fetchone()
        if row is None:
            return
        shutil.rmtree(self.paths.skill_drafts_dir / draft_id, ignore_errors=True)
        self.conn.execute("UPDATE skills SET enabled=0,disabled_reason='user' WHERE export_id IN (SELECT id FROM skill_exports WHERE draft_id=?)", (draft_id,))
        self.conn.execute("UPDATE skill_exports SET draft_id=NULL WHERE draft_id=?", (draft_id,))
        self.conn.execute("DELETE FROM skill_drafts WHERE id=?", (draft_id,))
        if self.notifier:
            oid = self.notifier.enqueue(None, OutgoingKind.TEXT, {"text_key": "skill.draft_dropped", "params": {"name": row[0] or "未命名"}}, hold=False)
            self._announcements.append(oid)

    def sweep(self):
        dropped = []
        with transaction(self.conn):
            for (did,) in self.conn.execute("SELECT id FROM skill_drafts").fetchall():
                if self.stale(did):
                    self.drop(did)
                    dropped.append(did)
        return dropped

    def announcements(self):
        pending, self._announcements = self._announcements, []
        return pending

    def on_entries_dropped(self, entry_ids):
        self.sweep()

    def on_record_dropped(self, record_id):
        self.sweep()

    def on_any_drop(self):
        self.sweep()


def skill_drops(conn, paths):
    guard = SkillDraftGuard(conn, paths)
    return [guard.on_entries_dropped], [guard.on_any_drop], [guard.on_record_dropped]
