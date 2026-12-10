"""人格存储：新建、改名、排序、共享开关、软删和对话标题拼接。"""
from __future__ import annotations

import secrets
import sqlite3
from dataclasses import dataclass

from megent.db import now_iso, transaction

DEFAULT_PERSONA = "pe_me"
SHARED_BLOCKS = ("people", "projects", "expertise")
NAME_MAX = 30
ABOUT_MAX = 200

_COLS = "id, name, about, position, share_work, deleted_at"


@dataclass(frozen=True)
class Persona:
    id: str
    name: str
    about: str
    position: int
    share_work: bool
    deleted: bool


class PersonaError(ValueError):
    def __init__(self, code: str, message: str | None = None) -> None:
        super().__init__(message or code)
        self.code = code


def who_label(conn: sqlite3.Connection, persona_id: str) -> str:
    """给后台提示模板填 $who：默认人格是"用户"，其他人格是人格名。"""
    if not persona_id or persona_id == DEFAULT_PERSONA:
        return "用户"
    row = conn.execute("SELECT name FROM personas WHERE id=?", (persona_id,)).fetchone()
    return row[0] if row and row[0] else "用户"


def _row(r: tuple) -> Persona:
    return Persona(
        id=r[0],
        name=r[1],
        about=r[2],
        position=int(r[3]),
        share_work=bool(r[4]),
        deleted=r[5] is not None,
    )


def _check_name(name: str) -> str:
    cleaned = name.strip()
    if not cleaned or len(cleaned) > NAME_MAX:
        raise PersonaError("bad_name")
    return cleaned


def _check_about(about: str) -> str:
    cleaned = about.strip()
    if len(cleaned) > ABOUT_MAX:
        raise PersonaError("bad_about")
    return cleaned


class PersonaStore:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def list(self) -> list[Persona]:
        rows = self._conn.execute(
            f"SELECT {_COLS} FROM personas WHERE deleted_at IS NULL ORDER BY position, rowid"
        ).fetchall()
        return [_row(r) for r in rows]

    def all_names(self) -> list[str]:
        """所有非默认人格的名字（含已删除），用于技能包导出脱敏。"""
        rows = self._conn.execute(
            "SELECT name FROM personas WHERE id <> ? ORDER BY position, rowid",
            (DEFAULT_PERSONA,),
        ).fetchall()
        return [r[0] for r in rows if r[0]]

    def get(self, persona_id: str) -> Persona:
        row = self._conn.execute(
            f"SELECT {_COLS} FROM personas WHERE id=?", (persona_id,)
        ).fetchone()
        if row is None:
            raise PersonaError("not_found")
        return _row(row)

    def first_id(self) -> str:
        row = self._conn.execute(
            "SELECT id FROM personas WHERE deleted_at IS NULL ORDER BY position, rowid LIMIT 1"
        ).fetchone()
        return row[0] if row is not None else DEFAULT_PERSONA

    def create(self, name: str, about: str = "") -> Persona:
        clean_name = _check_name(name)
        clean_about = _check_about(about)
        with transaction(self._conn):
            if self._conn.execute(
                "SELECT 1 FROM personas WHERE name=? AND deleted_at IS NULL", (clean_name,)
            ).fetchone():
                raise PersonaError("duplicate")
            pos = self._conn.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM personas").fetchone()[0]
            pid = "pe_" + secrets.token_hex(4)
            self._conn.execute(
                "INSERT INTO personas (id, name, about, position, share_work, created_at, deleted_at) "
                "VALUES (?,?,?,?,0,?,NULL)",
                (pid, clean_name, clean_about, pos, now_iso()),
            )
        return self.get(pid)

    def update(
        self,
        persona_id: str,
        *,
        name: str | None = None,
        about: str | None = None,
        share_work: bool | None = None,
    ) -> Persona:
        with transaction(self._conn):
            current = self.get(persona_id)
            if current.deleted:
                raise PersonaError("deleted")
            if share_work is not None and persona_id == DEFAULT_PERSONA:
                raise PersonaError("default")
            sets: list[str] = []
            params: list = []
            if name is not None:
                clean_name = _check_name(name)
                if clean_name != current.name and self._conn.execute(
                    "SELECT 1 FROM personas WHERE name=? AND deleted_at IS NULL AND id<>?",
                    (clean_name, persona_id),
                ).fetchone():
                    raise PersonaError("duplicate")
                sets.append("name=?")
                params.append(clean_name)
            if about is not None:
                sets.append("about=?")
                params.append(_check_about(about))
            if share_work is not None:
                sets.append("share_work=?")
                params.append(int(bool(share_work)))
            if sets:
                params.append(persona_id)
                self._conn.execute(f"UPDATE personas SET {', '.join(sets)} WHERE id=?", params)
        return self.get(persona_id)

    def move(self, persona_id: str, delta: int) -> list[Persona]:
        if delta not in (-1, 1):
            raise ValueError(f"delta must be -1 or 1, got {delta}")
        with transaction(self._conn):
            current = self.get(persona_id)
            if current.deleted:
                raise PersonaError("deleted")
            items = self.list()
            idx = next((i for i, p in enumerate(items) if p.id == persona_id), -1)
            target = idx + delta
            if idx >= 0 and 0 <= target < len(items):
                a, b = items[idx], items[target]
                self._conn.execute("UPDATE personas SET position=? WHERE id=?", (b.position, a.id))
                self._conn.execute("UPDATE personas SET position=? WHERE id=?", (a.position, b.id))
        return self.list()

    def mark_deleted(self, persona_id: str) -> None:
        with transaction(self._conn):
            current = self.get(persona_id)
            if current.deleted:
                raise PersonaError("deleted")
            if persona_id == DEFAULT_PERSONA or persona_id == self.first_id():
                raise PersonaError("default")
            self._conn.execute("UPDATE personas SET deleted_at=? WHERE id=?", (now_iso(), persona_id))

    def display_title(self, persona_id: str | None, title: str) -> str:
        if not persona_id or persona_id == DEFAULT_PERSONA:
            return title
        row = self._conn.execute("SELECT name FROM personas WHERE id=?", (persona_id,)).fetchone()
        if row is None or not row[0]:
            return title
        return f"{row[0]} · {title}"
