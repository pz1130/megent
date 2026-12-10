"""SQLite + on-disk storage and FTS5 search for installed skill packs."""
from __future__ import annotations

import json
import os
import secrets
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from megent.db import transaction
from megent.harness.limits import SKILL_FIND_PAGE
from megent.paths import Paths
from megent.plugins.effective import skill_on_sql
from megent.search.tokenize import build_match, index_text
from megent.skills.fingerprint import skill_tree_sha256
from megent.skills.pack import PackInfo

_SKILL_COLS = (
    "seq, id, name, description, origin, origin_url, drawer, enabled, disabled_reason,"
    " from_others, has_scripts, script_langs, tree_sha256, body, export_id,"
    " created_at, last_used_at, use_count, own_enabled, plugin_id"
)


def _skill_select(alias: str = "s") -> str:
    parts = []
    for col in _SKILL_COLS.split(", "):
        if col == "enabled":
            parts.append(f"{skill_on_sql(alias)} AS enabled")
        elif col == "own_enabled":
            parts.append(f"{alias}.enabled AS own_enabled")
        elif col == "plugin_id":
            parts.append(f"{alias}.plugin_id")
        else:
            parts.append(f"{alias}.{col}")
    return ", ".join(parts)


SHARED = "both"


def _visible_sql(alias: str = "s") -> str:
    """Skills a task in a drawer sees: that drawer's own, plus shared ones it has no same-name pack for.
    Takes the drawer twice as parameters."""
    return (f"({alias}.drawer=? OR ({alias}.drawer='{SHARED}' AND NOT EXISTS ("
            f"SELECT 1 FROM skills o WHERE o.drawer=? AND o.name={alias}.name)))")


def _row_dict(row: tuple) -> dict[str, Any]:
    d = dict(zip(_SKILL_COLS.split(", "), row, strict=True))
    d["script_langs"] = json.loads(d["script_langs"]) if isinstance(d["script_langs"], str) else list(d["script_langs"])
    return d


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat(timespec="seconds")


def chmod_ro(root: Path) -> None:
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        for fn in filenames:
            os.chmod(os.path.join(dirpath, fn), 0o444)
        for dn in dirnames:
            os.chmod(os.path.join(dirpath, dn), 0o555)
    os.chmod(root, 0o555)


_chmod_ro = chmod_ro


def rmtree_ro(root: Path) -> None:
    if not root.exists():
        return
    os.chmod(root, 0o700)
    for dirpath, dirnames, filenames in os.walk(root):
        os.chmod(dirpath, 0o700)
        for dn in dirnames:
            os.chmod(os.path.join(dirpath, dn), 0o700)
        for fn in filenames:
            os.chmod(os.path.join(dirpath, fn), 0o600)
    shutil.rmtree(root, ignore_errors=True)


_chmod_rw_and_rmtree = rmtree_ro


class SkillStore:
    def __init__(self, conn, paths: Paths, clock=time.time) -> None:
        self._conn = conn
        self._paths = paths
        self._clock = clock

    def new_id(self) -> str:
        return f"s_{secrets.token_hex(4)}"

    def dir_of(self, skill_id: str) -> Path:
        return self._paths.skills_dir / skill_id

    def add_in_txn(
        self,
        info: PackInfo,
        *,
        drawer: str,
        origin: str,
        origin_url: str | None,
        from_others: bool,
        export_id: str | None = None,
        name: str | None = None,
    ) -> str:
        sid = self.new_id()
        dest = self.dir_of(sid)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(info.root, dest, symlinks=False)
        chmod_ro(dest)
        sha = skill_tree_sha256(dest)
        final_name = name or info.name
        now = _iso(self._clock())

        cur = self._conn.execute(
            "INSERT INTO skills (id, name, description, origin, origin_url, drawer, enabled,"
            " from_others, has_scripts, script_langs, tree_sha256, body, export_id, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)",
            (
                sid,
                final_name,
                info.description,
                origin,
                origin_url,
                drawer,
                1 if from_others else 0,
                1 if info.has_scripts else 0,
                json.dumps(info.script_langs, ensure_ascii=False),
                sha,
                info.body,
                export_id,
                now,
            ),
        )
        seq = int(cur.lastrowid)
        self._conn.execute(
            "INSERT INTO skill_fts(rowid, name, description, body) VALUES (?, ?, ?, ?)",
            (seq, index_text(final_name), index_text(info.description), index_text(info.body)),
        )
        return sid

    def get(self, skill_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(f"SELECT {_skill_select()} FROM skills s WHERE s.id=?", (skill_id,)).fetchone()
        return _row_dict(row) if row is not None else None

    def by_name(self, drawer: str, name: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            f"SELECT {_skill_select()} FROM skills s WHERE s.drawer=? AND s.name=?",
            (drawer, name),
        ).fetchone()
        return _row_dict(row) if row is not None else None

    def for_task(self, drawer: str, name: str) -> dict[str, Any] | None:
        """The pack a task in `drawer` gets under `name`: the drawer's own wins over a shared one."""
        row = self._conn.execute(
            f"SELECT {_skill_select()} FROM skills s WHERE s.name=? AND s.drawer IN (?, '{SHARED}')"
            f" ORDER BY s.drawer='{SHARED}' LIMIT 1",
            (name, drawer),
        ).fetchone()
        return _row_dict(row) if row is not None else None

    def set_drawer_in_txn(self, skill_id: str, drawer: str) -> None:
        self._conn.execute("UPDATE skills SET drawer=? WHERE id=?", (drawer, skill_id))

    def list(self, drawer: str | None = None) -> list[dict[str, Any]]:
        if drawer is None:
            rows = self._conn.execute(f"SELECT {_skill_select()} FROM skills s ORDER BY s.created_at DESC, s.seq DESC").fetchall()
        else:
            rows = self._conn.execute(
                f"SELECT {_skill_select()} FROM skills s WHERE s.drawer=? ORDER BY s.created_at DESC, s.seq DESC",
                (drawer,),
            ).fetchall()
        return [_row_dict(r) for r in rows]

    def enabled(self, drawer: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            f"SELECT {_skill_select()} FROM skills s WHERE {_visible_sql()} AND {skill_on_sql('s')}"
            " ORDER BY COALESCE(s.last_used_at, s.created_at) DESC, s.seq DESC",
            (drawer, drawer),
        ).fetchall()
        return [_row_dict(r) for r in rows]

    def set_enabled_in_txn(self, skill_id: str, on: bool, reason: str = "user") -> None:
        if on:
            self._conn.execute(
                "UPDATE skills SET enabled=1, disabled_reason=NULL WHERE id=?",
                (skill_id,),
            )
        else:
            self._conn.execute(
                "UPDATE skills SET enabled=0, disabled_reason=? WHERE id=?",
                (reason, skill_id),
            )

    def delete_row_in_txn(self, skill_id: str):
        row = self.get(skill_id)
        if row is None:
            return None
        self._conn.execute("DELETE FROM skill_fts WHERE rowid=?", (int(row["seq"]),))
        self._conn.execute("DELETE FROM skills WHERE id=?", (skill_id,))
        return self.dir_of(skill_id)

    def delete(self, skill_id: str) -> None:
        with transaction(self._conn):
            path = self.delete_row_in_txn(skill_id)
        if path is not None:
            rmtree_ro(path)

    def find(self, drawer: str, query: str, page: int) -> tuple[list[dict[str, Any]], int]:
        page = max(1, int(page))
        offset = (page - 1) * SKILL_FIND_PAGE
        q = (query or "").strip()
        if not q:
            total = int(
                self._conn.execute(
                    f"SELECT count(*) FROM skills s WHERE {_visible_sql()} AND {skill_on_sql('s')}",
                    (drawer, drawer),
                ).fetchone()[0]
            )
            rows = self._conn.execute(
                f"SELECT {_skill_select()} FROM skills s WHERE {_visible_sql()} AND {skill_on_sql('s')}"
                " ORDER BY s.name ASC LIMIT ? OFFSET ?",
                (drawer, drawer, SKILL_FIND_PAGE, offset),
            ).fetchall()
            return [_row_dict(r) for r in rows], total

        match_expr = build_match([q])
        if not match_expr:
            return [], 0
        total = int(
            self._conn.execute(
                "SELECT count(*) FROM skill_fts f JOIN skills s ON s.seq = f.rowid"
                f" WHERE skill_fts MATCH ? AND {_visible_sql()} AND {skill_on_sql('s')}",
                (match_expr, drawer, drawer),
            ).fetchone()[0]
        )
        rows = self._conn.execute(
            f"SELECT {_skill_select()} FROM skill_fts f JOIN skills s ON s.seq = f.rowid"
            f" WHERE skill_fts MATCH ? AND {_visible_sql()} AND {skill_on_sql('s')}"
            " ORDER BY bm25(skill_fts) LIMIT ? OFFSET ?",
            (match_expr, drawer, drawer, SKILL_FIND_PAGE, offset),
        ).fetchall()
        return [_row_dict(r) for r in rows], total

    def record_use_in_txn(self, task_id: str, skill: dict[str, Any], tool: str) -> None:
        now = _iso(self._clock())
        self._conn.execute(
            "INSERT INTO skill_uses (task_id, skill_id, tree_sha256, tool, name, origin, from_others, at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                task_id,
                skill["id"],
                skill["tree_sha256"],
                tool,
                skill["name"],
                skill["origin"],
                int(skill["from_others"]),
                now,
            ),
        )
        self._conn.execute(
            "UPDATE skills SET use_count = use_count + 1, last_used_at=? WHERE id=?",
            (now, skill["id"]),
        )

    def uses_of_task_chain(self, task_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "WITH RECURSIVE chain(id) AS ("
            "  SELECT ? "
            "  UNION ALL "
            "  SELECT t.follows_task FROM tasks t JOIN chain c ON t.id = c.id WHERE t.follows_task IS NOT NULL"
            ") "
            "SELECT u.id, u.task_id, u.skill_id, u.tree_sha256, u.tool, u.name, u.origin, u.from_others, u.at "
            "FROM skill_uses u JOIN chain c ON u.task_id = c.id ORDER BY u.id",
            (task_id,),
        ).fetchall()
        cols = ("id", "task_id", "skill_id", "tree_sha256", "tool", "name", "origin", "from_others", "at")
        return [dict(zip(cols, r, strict=True)) for r in rows]
