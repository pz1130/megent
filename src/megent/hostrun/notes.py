"""Per-task workdir/folder step notes and /workspace legacy path mapping."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING

from megent.db import transaction
from megent.drawers import TASK_DRAWERS
from megent.harness.turns import StepAdd
from megent.hostrun.folders import describe_for_task, for_drawer
from megent.i18n import t
from megent.paths import LEGACY_WORKDIR, Paths
from megent.tasks.store import Lease, TaskConfig

if TYPE_CHECKING:
    from megent.settings import Settings


def map_legacy_path(path: str, workdir: Path) -> str:
    """Translate legacy /workspace paths to the real host workdir; leave other paths untouched."""
    if path == LEGACY_WORKDIR:
        return str(workdir)
    prefix = LEGACY_WORKDIR + "/"
    if path.startswith(prefix):
        return str(Path(workdir) / path[len(prefix) :])
    return path


class HostNotes:
    """Injects initial workdir/folder notes and folder-change updates at the start of reasoning steps."""

    def __init__(self, conn: sqlite3.Connection, paths: Paths, settings: Settings) -> None:
        self._conn = conn
        self._paths = paths
        self._settings = settings

    def step_hook(self, lease: Lease, cfg: TaskConfig) -> StepAdd | None:
        """Return StepAdd notes if workdir or drawer folder visibility needs to be told to the model."""
        if cfg.drawer not in TASK_DRAWERS:
            return None

        task_id = lease.task_id
        workdir = self._paths.task_dirs(task_id).work
        desc = describe_for_task(self._settings, cfg.drawer.value)
        cur_hash = hashlib.sha256((desc or "").encode("utf-8")).hexdigest()

        notes: list[str] = []
        with transaction(self._conn):
            row = self._conn.execute(
                "SELECT workdir_noted, folders_hash FROM host_notes WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            workdir_noted = row[0] if row is not None else 0
            prev_hash = row[1] if row is not None else None

            if not workdir_noted:
                notes.append(t("task.workdir_note", path=str(workdir)))
                has_legacy = self._conn.execute(
                    "SELECT 1 FROM entries WHERE session_id = ? AND deleted = 0 "
                    "AND instr(content, ?) > 0 LIMIT 1",
                    (cfg.session_id, LEGACY_WORKDIR),
                ).fetchone()
                if has_legacy is not None:
                    notes.append(t("task.workdir_moved", path=str(workdir)))

            if prev_hash is None:
                if desc is not None:
                    notes.append(desc)
            elif cur_hash != prev_hash:
                folders = for_drawer(self._settings, cfg.drawer.value)
                lines = (
                    "\n".join(f"- {f.path}（{t(f'folders.access.{f.access}')}）" for f in folders)
                    if folders
                    else "（没有）"
                )
                notes.append(t("task.folders_changed", lines=lines))

            if not workdir_noted or prev_hash != cur_hash:
                self._conn.execute(
                    "INSERT INTO host_notes (task_id, workdir_noted, folders_hash) VALUES (?, 1, ?) "
                    "ON CONFLICT(task_id) DO UPDATE SET workdir_noted = 1, folders_hash = excluded.folders_hash",
                    (task_id, cur_hash),
                )

        return StepAdd(notes=notes) if notes else None
