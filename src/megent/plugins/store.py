"""插件记录和只读的插件目录。"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from megent.paths import Paths
from megent.skills.fingerprint import skill_tree_sha256
from megent.skills.store import chmod_ro, rmtree_ro

_LIST_FIELDS = {"skipped", "failed", "deleted_parts"}
_FIELDS = {
    "version", "description", "author", "tree_sha256", "skipped", "failed",
    "deleted_parts", "enabled", "url", "source",
}


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat(timespec="seconds")


def _row(row: tuple) -> dict[str, Any]:
    cols = (
        "id", "name", "version", "description", "author", "source", "url", "drawer",
        "enabled", "tree_sha256", "skipped", "failed", "deleted_parts", "imported_at", "updated_at",
    )
    data = dict(zip(cols, row, strict=True))
    for key in _LIST_FIELDS:
        raw = data[key]
        data[key] = json.loads(raw) if isinstance(raw, str) else raw
    data["enabled"] = bool(data["enabled"])
    return data


class PluginStore:
    def __init__(self, conn, paths: Paths, clock=time.time) -> None:
        self._conn = conn
        self._paths = paths
        self._clock = clock

    def new_id(self) -> str:
        return f"p_{secrets.token_hex(4)}"

    def dir_of(self, pid: str) -> Path:
        return self._paths.plugins_dir / pid

    def place_dir(self, pid: str, src: Path) -> str:
        dest = self.dir_of(pid)
        if dest.exists():
            raise FileExistsError(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, dest, symlinks=False)
        chmod_ro(dest)
        return skill_tree_sha256(dest)

    def swap_dir(self, pid: str, src: Path) -> str:
        parent = self._paths.plugins_dir
        parent.mkdir(parents=True, exist_ok=True)
        incoming = parent / f".incoming-{pid}"
        old = parent / f".old-{pid}"
        dest = self.dir_of(pid)
        rmtree_ro(incoming)
        shutil.copytree(src, incoming, symlinks=False)
        chmod_ro(incoming)
        if old.exists():
            rmtree_ro(old)
        if dest.exists():
            os.rename(dest, old)
        os.rename(incoming, dest)
        rmtree_ro(old)
        return skill_tree_sha256(dest)

    def remove_dir(self, pid: str) -> None:
        rmtree_ro(self.dir_of(pid))

    def add_in_txn(self, *, pid, name, version, description, author, source, url, drawer, tree_sha256,
                   skipped: list[dict], failed: list[dict]) -> None:
        now = _iso(self._clock())
        self._conn.execute(
            "INSERT INTO plugins (id, name, version, description, author, source, url, drawer, tree_sha256,"
            " skipped, failed, imported_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (pid, name, version, description, author, source, url, drawer, tree_sha256,
             json.dumps(skipped, ensure_ascii=False), json.dumps(failed, ensure_ascii=False), now, now),
        )

    def update_in_txn(self, pid, **fields) -> None:
        unknown = set(fields) - _FIELDS
        if unknown:
            raise ValueError(f"不能改这些字段：{sorted(unknown)}")
        sets = []
        values: list[Any] = []
        for key, value in fields.items():
            if key in _LIST_FIELDS:
                value = json.dumps(value, ensure_ascii=False)
            sets.append(f"{key}=?")
            values.append(value)
        sets.append("updated_at=?")
        values.append(_iso(self._clock()))
        values.append(pid)
        self._conn.execute(f"UPDATE plugins SET {', '.join(sets)} WHERE id=?", values)

    def get(self, pid) -> dict | None:
        row = self._conn.execute(
            "SELECT id, name, version, description, author, source, url, drawer, enabled, tree_sha256,"
            " skipped, failed, deleted_parts, imported_at, updated_at FROM plugins WHERE id=?",
            (pid,),
        ).fetchone()
        return _row(row) if row else None

    def by_name(self, drawer, name) -> dict | None:
        row = self._conn.execute(
            "SELECT id, name, version, description, author, source, url, drawer, enabled, tree_sha256,"
            " skipped, failed, deleted_parts, imported_at, updated_at FROM plugins WHERE drawer=? AND name=?",
            (drawer, name),
        ).fetchone()
        return _row(row) if row else None

    def list(self, drawer: str | None = None) -> list[dict]:
        sql = (
            "SELECT id, name, version, description, author, source, url, drawer, enabled, tree_sha256,"
            " skipped, failed, deleted_parts, imported_at, updated_at FROM plugins"
        )
        if drawer is None:
            rows = self._conn.execute(sql + " ORDER BY name").fetchall()
        else:
            rows = self._conn.execute(sql + " WHERE drawer=? ORDER BY name", (drawer,)).fetchall()
        return [_row(row) for row in rows]

    def delete_row_in_txn(self, pid) -> None:
        self._conn.execute("DELETE FROM plugin_connectors WHERE plugin_id=?", (pid,))
        self._conn.execute("DELETE FROM plugins WHERE id=?", (pid,))

    def link_in_txn(self, pid, cid, *, orig_name, created: bool, config_key: str) -> None:
        self._conn.execute(
            "INSERT INTO plugin_connectors (plugin_id, connector_id, orig_name, created_by_plugin, config_key)"
            " VALUES (?, ?, ?, ?, ?)",
            (pid, cid, orig_name, 1 if created else 0, config_key),
        )

    def unlink_in_txn(self, pid, cid) -> None:
        self._conn.execute(
            "DELETE FROM plugin_connectors WHERE plugin_id=? AND connector_id=?",
            (pid, cid),
        )

    def links(self, pid) -> list[dict]:
        rows = self._conn.execute(
            "SELECT connector_id, orig_name, created_by_plugin, config_key FROM plugin_connectors WHERE plugin_id=?",
            (pid,),
        ).fetchall()
        return [
            {"connector_id": r[0], "orig_name": r[1], "created_by_plugin": bool(r[2]), "config_key": r[3]}
            for r in rows
        ]

    def plugins_of(self, cid) -> list[str]:
        rows = self._conn.execute(
            "SELECT plugin_id FROM plugin_connectors WHERE connector_id=? ORDER BY plugin_id",
            (cid,),
        ).fetchall()
        return [r[0] for r in rows]

    def skills_of(self, pid) -> list[dict]:
        rows = self._conn.execute(
            "SELECT id, name, enabled FROM skills WHERE plugin_id=?",
            (pid,),
        ).fetchall()
        return [{"id": r[0], "name": r[1], "enabled": r[2]} for r in rows]

    def add_deleted_in_txn(self, pid, kind: str, name: str) -> None:
        row = self.get(pid)
        if row is None:
            raise KeyError(pid)
        parts = list(row["deleted_parts"])
        item = {"kind": kind, "name": name}
        if item not in parts:
            parts.append(item)
        self.update_in_txn(pid, deleted_parts=parts)
