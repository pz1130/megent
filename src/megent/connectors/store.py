"""SQLite persistence for installed connectors and their inspected MCP functions."""
from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from typing import Any

from megent.connectors.tiers import floor_tier
from megent.db import transaction
from megent.plugins.effective import connector_on_sql

_CONN_COLS = (
    "id, name, title, source, package, version, drawer, status, env, argv,"
    " tree_sha256, installed_by_task, installed_for_step, reason, card_id,"
    " created_at, authorized_at, removed_at,"
    " kind, added_by, enabled, url, auth, origin, auth_epoch, local_ok,"
    " headers, oauth_meta, paste_view, last_called_at, last_error, login_notice_at,"
    " own_enabled, plugin_root"
)
_FN_COLS = "connector_id, name, description, input_schema, hints, suggested_tier, tier, enabled"


def _conn_select(alias: str = "c") -> str:
    parts = []
    for col in _CONN_COLS.split(", "):
        if col == "enabled":
            parts.append(f"{connector_on_sql(alias)} AS enabled")
        elif col == "own_enabled":
            parts.append(f"{alias}.enabled AS own_enabled")
        elif col == "plugin_root":
            parts.append(f"{alias}.plugin_root")
        else:
            parts.append(f"{alias}.{col}")
    return ", ".join(parts)


def _row_dict(row: tuple) -> dict[str, Any]:
    return dict(zip(_CONN_COLS.split(", "), row, strict=True))


def _fn_dict(row: tuple) -> dict[str, Any]:
    return {
        "connector_id": row[0],
        "name": row[1],
        "description": row[2],
        "input_schema": json.loads(row[3]) if row[3] else {},
        "hints": json.loads(row[4]) if row[4] else {},
        "suggested_tier": int(row[5]),
        "tier": int(row[6]) if row[6] is not None else None,
        "enabled": bool(row[7]),
    }


def effective_tier(fn: dict[str, Any]) -> int:
    """所有用到档位的地方一律用它：按当前说明重算下限兜底。"""
    base = int(fn["tier"]) if fn.get("tier") is not None else 2
    return max(base, floor_tier(str(fn.get("name") or ""), str(fn.get("description") or "")))


def missing_secrets(row: dict[str, Any]) -> list[str]:
    """返回 env 和 headers 里 required 且未填的项名。"""
    out: list[str] = []
    for col in ("env", "headers"):
        raw = row.get(col)
        items = json.loads(raw) if isinstance(raw, str) and raw else (raw if isinstance(raw, list) else [])
        for it in items:
            if isinstance(it, dict) and it.get("required") and not it.get("filled"):
                name = str(it.get("name") or "")
                if name and name not in out:
                    out.append(name)
    return out


def display_state(row: dict[str, Any], missing: list[str]) -> str:
    """统一显示状态：removed > off > error > awaiting_login > login_expired > ready > awaiting_secret > awaiting_tiers。"""
    status = row.get("status")
    if status == "removed":
        return "removed"
    if not row.get("enabled", 1):
        return "off"
    if status == "error":
        return "error"
    if status == "awaiting_login":
        return "awaiting_login"
    if status == "login_expired":
        return "login_expired"
    if status == "authorized":
        return "ready"
    if status == "installed" and missing:
        return "awaiting_secret"
    return "awaiting_tiers"


def record_event_in_txn(
    conn,
    connector_id: str,
    by: str,
    event: str,
    detail: dict[str, Any] | None = None,
    *,
    clock=time.time,
) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO connector_events (connector_id, at, by, event, detail) VALUES (?, ?, ?, ?, ?)",
            (connector_id, _iso(clock()), by, event, json.dumps(detail or {}, ensure_ascii=False)),
        )


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class ConnectorStore:
    """CRUD helpers over `connectors` and `connector_functions` tables."""

    def __init__(self, conn, clock=time.time) -> None:
        self._conn = conn
        self._clock = clock

    def get(self, connector_id: str) -> dict[str, Any]:
        row = self._conn.execute(f"SELECT {_conn_select()} FROM connectors c WHERE c.id=?", (connector_id,)).fetchone()
        if row is None:
            raise KeyError(connector_id)
        return _row_dict(row)

    def by_name(self, name: str, drawer: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            f"SELECT {_conn_select()} FROM connectors c WHERE c.drawer=? AND c.name=? AND c.status != 'removed' LIMIT 1",
            (drawer, name),
        ).fetchone()
        return _row_dict(row) if row is not None else None

    def by_title(self, title: str, drawer: str | None = None) -> list[dict[str, Any]]:
        if drawer is None:
            rows = self._conn.execute(
                f"SELECT {_conn_select()} FROM connectors c WHERE c.status != 'removed' AND lower(c.title)=lower(?)"
                " ORDER BY c.created_at, c.rowid",
                (title,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                f"SELECT {_conn_select()} FROM connectors c WHERE c.status != 'removed' AND lower(c.title)=lower(?) AND c.drawer=?"
                " ORDER BY c.created_at, c.rowid",
                (title, drawer),
            ).fetchall()
        return [_row_dict(r) for r in rows]

    def live(self, drawer: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            f"SELECT {_conn_select()} FROM connectors c WHERE c.drawer=? AND c.status='authorized' AND {connector_on_sql('c')} ORDER BY c.created_at, c.rowid",
            (drawer,),
        ).fetchall()
        return [_row_dict(r) for r in rows]

    def all_non_removed(self, drawer: str | None = None) -> list[dict[str, Any]]:
        if drawer is None:
            rows = self._conn.execute(
                f"SELECT {_conn_select()} FROM connectors c WHERE c.status != 'removed' ORDER BY c.created_at, c.rowid"
            ).fetchall()
        else:
            rows = self._conn.execute(
                f"SELECT {_conn_select()} FROM connectors c WHERE c.drawer=? AND c.status != 'removed' ORDER BY c.created_at, c.rowid",
                (drawer,),
            ).fetchall()
        return [_row_dict(r) for r in rows]

    def functions(self, connector_id: str, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        sql = f"SELECT {_FN_COLS} FROM connector_functions WHERE connector_id=?"
        if enabled_only:
            sql += " AND enabled=1"
        sql += " ORDER BY rowid"
        rows = self._conn.execute(sql, (connector_id,)).fetchall()
        return [_fn_dict(r) for r in rows]

    def merge_functions_in_txn(self, connector_id: str, functions: list[dict[str, Any]]) -> list[str]:
        """按名字保留已有的 tier 与 enabled，按新说明重算 floor_tier，返回被提高档位的功能名列表。"""
        raised: list[str] = []
        with transaction(self._conn):
            existing = {
                r[0]: (int(r[1]) if r[1] is not None else None, int(r[2]))
                for r in self._conn.execute(
                    "SELECT name, tier, enabled FROM connector_functions WHERE connector_id=?",
                    (connector_id,),
                ).fetchall()
            }
            self._conn.execute("DELETE FROM connector_functions WHERE connector_id=?", (connector_id,))
            for fn in functions:
                name = str(fn["name"])
                desc = str(fn.get("description") or "")
                schema = fn.get("input_schema") if "input_schema" in fn else fn.get("inputSchema") or {}
                hints = fn.get("hints") if "hints" in fn else fn.get("annotations") or {}
                suggested = max(int(fn.get("suggested_tier") or 2), floor_tier(name, desc))
                if name in existing:
                    old_tier, old_enabled = existing[name]
                    if old_tier is not None:
                        fl = floor_tier(name, desc)
                        if old_tier < fl:
                            new_tier: int | None = fl
                            raised.append(name)
                        else:
                            new_tier = old_tier
                    else:
                        new_tier = None
                    enabled = old_enabled
                else:
                    new_tier = None
                    enabled = 1
                self._conn.execute(
                    "INSERT INTO connector_functions"
                    " (connector_id, name, description, input_schema, hints, suggested_tier, tier, enabled)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        connector_id,
                        name,
                        desc,
                        json.dumps(schema, ensure_ascii=False),
                        json.dumps(hints, ensure_ascii=False),
                        suggested,
                        new_tier,
                        enabled,
                    ),
                )
        return raised

    def set_functions_in_txn(self, connector_id: str, functions: list[dict[str, Any]]) -> None:
        with transaction(self._conn):
            self._conn.execute("DELETE FROM connector_functions WHERE connector_id=?", (connector_id,))
            for fn in functions:
                schema = fn.get("input_schema") if "input_schema" in fn else fn.get("inputSchema") or {}
                hints = fn.get("hints") if "hints" in fn else fn.get("annotations") or {}
                suggested = int(fn.get("suggested_tier") or 2)
                self._conn.execute(
                    "INSERT INTO connector_functions"
                    " (connector_id, name, description, input_schema, hints, suggested_tier, tier)"
                    " VALUES (?, ?, ?, ?, ?, ?, NULL)",
                    (
                        connector_id,
                        str(fn["name"]),
                        str(fn.get("description") or ""),
                        json.dumps(schema, ensure_ascii=False),
                        json.dumps(hints, ensure_ascii=False),
                        suggested,
                    ),
                )

    def set_status_in_txn(self, connector_id: str, status: str) -> None:
        now = _iso(self._clock())
        with transaction(self._conn):
            if status == "authorized":
                self._conn.execute(
                    "UPDATE connectors SET status='authorized', authorized_at=? WHERE id=?",
                    (now, connector_id),
                )
            elif status == "removed":
                self._conn.execute(
                    "UPDATE connectors SET status='removed', removed_at=? WHERE id=?",
                    (now, connector_id),
                )
            else:
                self._conn.execute("UPDATE connectors SET status=? WHERE id=?", (status, connector_id))
