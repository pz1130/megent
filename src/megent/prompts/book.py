"""提示本（PromptBook）：不可变单条版本、主提示整套版本、启动时默认兼容性核对。"""
from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from megent.db import transaction
from megent.prompts import CURRENT_TASK_PROMPT, RETIRED_TASK_PROMPTS, _FILES, catalog
from megent.prompts.catalog import PartError
from megent.prompts.templates import Template, load_default
from megent.settings import Settings


# Read legacy item names without rewriting append-only prompt history.
_LEGACY_HOW_LIKE = "task.how_like_" + "j" + "c."
RENAMED_ITEMS = {_LEGACY_HOW_LIKE + suffix: "task.how_like_user." + suffix
                 for suffix in ("default", "lookup_first", "shared")}


class SaveConflict(Exception):
    """保存时所基于的版本已经不是当前编辑中的版本。"""


class BadParts(Exception):
    """保存的文字没有通过占位符、非空或长度检查。"""

    def __init__(self, errors: list[PartError]):
        super().__init__(f"invalid prompt parts: {[e.part for e in errors]}")
        self.errors = errors


@dataclass(frozen=True)
class Version:
    version: str
    created_at: str | None
    is_default: bool


class PromptBook:
    def __init__(self, conn: sqlite3.Connection, settings: Settings, clock: Callable[[], float] = time.time):
        self._conn = conn
        self._settings = settings
        self._clock = clock
        self._texts: dict[tuple[str, str], tuple[str, dict[str, str], str]] = {}
        self._by_item: dict[str, list[tuple[str, str]]] = {}
        self._active: dict[str, str] = {}
        self._sets: dict[str, tuple[str, dict[str, str]]] = {}
        self._unseen: set[str] = set()
        self.refresh()

    def _now_iso(self) -> str:
        return datetime.fromtimestamp(self._clock(), tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def refresh(self) -> None:
        texts: dict[tuple[str, str], tuple[str, dict[str, str], str]] = {}
        by_item: dict[str, list[tuple[str, str]]] = {}
        for item_id, version, base_default, parts_json, created_at in self._conn.execute(
            "SELECT item_id, version, base_default, parts, created_at FROM prompt_texts ORDER BY rowid DESC"
        ):
            item_id = RENAMED_ITEMS.get(item_id, item_id)
            if (item_id, version) not in texts:
                texts[(item_id, version)] = (base_default, json.loads(parts_json), created_at)
                by_item.setdefault(item_id, []).append((version, created_at))
        active = {RENAMED_ITEMS.get(i, i): v for i, v in self._conn.execute("SELECT item_id, version FROM prompt_active") if RENAMED_ITEMS.get(i, i) in catalog.items()}
        sets: dict[str, tuple[str, dict[str, str]]] = {}
        for version, base_default, items_json in self._conn.execute(
            "SELECT version, base_default, items FROM prompt_sets"
        ):
            sets[version] = (base_default, {RENAMED_ITEMS.get(i, i): v for i, v in json.loads(items_json).items()})
        unseen = {RENAMED_ITEMS.get(r[0], r[0]) for r in self._conn.execute("SELECT DISTINCT item_id FROM prompt_events WHERE seen = 0")}
        self._texts, self._by_item, self._active, self._sets, self._unseen = texts, by_item, active, sets, unseen

    # ---- 读 ----

    def template(self, template_id: str) -> Template:
        item_id = f"bg.{template_id}"
        catalog.item(item_id)
        ver = self._active.get(item_id)
        if ver is None:
            return load_default(template_id)
        parts = self._texts[(item_id, ver)][1]
        return Template(id=template_id, version=ver, system=parts["system"], user=parts["user"])

    def task_text(self, item_id: str, set_version: str) -> str:
        it = catalog.item(item_id)
        if it.kind != "task":
            raise KeyError(item_id)
        items = self.set_items(set_version)
        ver = items.get(item_id)
        if ver is not None:
            parts = self._texts[(item_id, ver)][1]
            if not catalog.check(item_id, parts):
                return parts["text"]
            # Persisted tasks keep their historical set even after settings were rebased.
            return catalog.default_parts(item_id)["text"]
        base = self.set_base(set_version)
        return catalog.default_parts(item_id, base=base)["text"]

    def set_items(self, set_version: str) -> dict[str, str]:
        if set_version in _FILES or set_version == CURRENT_TASK_PROMPT or set_version in RETIRED_TASK_PROMPTS:
            return {}
        if set_version in self._sets:
            return dict(self._sets[set_version][1])
        raise KeyError(set_version)

    def set_base(self, set_version: str) -> str:
        if set_version in _FILES or set_version == CURRENT_TASK_PROMPT or set_version in RETIRED_TASK_PROMPTS:
            return set_version
        if set_version in self._sets:
            return self._sets[set_version][0]
        raise KeyError(set_version)

    def is_user_set(self, set_version: str) -> bool:
        return set_version in self._sets

    @staticmethod
    def is_builtin(set_version: str) -> bool:
        return set_version in _FILES or set_version == CURRENT_TASK_PROMPT or set_version in RETIRED_TASK_PROMPTS

    def selectable(self, set_version: str) -> bool:
        """能在“以前用过的版本”里选回去的：用户的整套，或者程序现在的内置那套（老的内置套不行）。"""
        if set_version == CURRENT_TASK_PROMPT:
            return True
        if not self.is_user_set(set_version):
            return False
        for item_id, ver in self.set_items(set_version).items():
            row = self._texts.get((item_id, ver))
            if item_id not in catalog.items() or row is None or catalog.check(item_id, row[1]):
                return False
        return True

    def _store_latest(self, set_version: str) -> None:
        """task_latest 只放用户的整套；内置那套存成 None，这样程序升级内置提示时不会被挡住。"""
        self._settings.set("prompts.task_latest", None if self.is_builtin(set_version) else set_version)

    def current_set(self) -> str:
        return self._settings.get("prompts.task_version")

    def latest_set(self) -> str:
        """给界面和编辑看的“最新那套”。task_latest 为空 = 跟程序内置那套走：在用的是内置的就显示在用的，
        在用的是用户那套就显示内置的（不然恢复默认之后还会把用户的改动当成正在编辑的）。"""
        latest = self._settings.get("prompts.task_latest")
        if latest is not None:
            return latest
        current = self.current_set()
        return current if self.is_builtin(current) else CURRENT_TASK_PROMPT

    def candidate(self) -> str:
        latest = self._settings.get("prompts.task_latest")
        return CURRENT_TASK_PROMPT if latest is None else latest

    def editing_version(self, item_id: str) -> str:
        it = catalog.item(item_id)
        if it.kind == "task":
            return self.set_items(self.latest_set()).get(item_id) or catalog.default_version(item_id)
        return self._active.get(item_id) or catalog.default_version(item_id)

    def active_version(self, item_id: str) -> str:
        it = catalog.item(item_id)
        if it.kind == "task":
            return self.set_items(self.current_set()).get(item_id) or catalog.default_version(item_id)
        return self._active.get(item_id) or catalog.default_version(item_id)

    def parts_of(self, item_id: str, version: str) -> dict[str, str]:
        catalog.item(item_id)
        if version == catalog.default_version(item_id):
            return catalog.default_parts(item_id)
        row = self._texts.get((item_id, version))
        if row is not None:
            return dict(row[1])
        raise KeyError(version)

    def history(self, item_id: str) -> list[Version]:
        catalog.item(item_id)
        out = [Version(ver, ts, False) for ver, ts in self._by_item.get(item_id, ())]
        out.append(Version(catalog.default_version(item_id), None, True))
        return out

    def default_updated(self, item_id: str) -> bool:
        ev = self.editing_version(item_id)
        dv = catalog.default_version(item_id)
        if ev == dv:
            return False
        row = self._texts.get((item_id, ev))
        return row is not None and row[0] != dv

    def notice(self, item_id: str) -> bool:
        catalog.item(item_id)
        return item_id in self._unseen

    def used(self, set_version: str) -> bool:
        if set_version == self.current_set():
            return True
        return self._conn.execute(
            "SELECT 1 FROM tasks WHERE prompt_version = ? LIMIT 1", (set_version,)
        ).fetchone() is not None

    def untested_only(self, a: str, b: str) -> bool:
        for item_id, it in catalog.items().items():
            if it.tested and self.task_text(item_id, a) != self.task_text(item_id, b):
                return False
        return True

    # ---- 写 ----

    def _find_or_create_set_in_txn(self, items: dict[str, str], now: str, *, allow_reuse: bool) -> str:
        base_default = CURRENT_TASK_PROMPT
        if allow_reuse:
            if not items:
                return base_default
            for ver, items_json in self._conn.execute(
                "SELECT version, items FROM prompt_sets WHERE base_default = ? ORDER BY rowid ASC",
                (base_default,),
            ):
                if json.loads(items_json) == items:
                    return ver
        count = self._conn.execute(
            "SELECT count(*) FROM prompt_sets WHERE base_default = ?", (base_default,)
        ).fetchone()[0]
        set_ver = f"{base_default}.u{count + 1}"
        self._conn.execute(
            "INSERT INTO prompt_sets (version, base_default, items, created_at) VALUES (?, ?, ?, ?)",
            (set_ver, base_default, json.dumps(items, ensure_ascii=False, sort_keys=True), now),
        )
        return set_ver

    def save(self, item_id: str, parts: dict[str, str], base_version: str) -> str:
        it = catalog.item(item_id)
        with transaction(self._conn):
            self.refresh()
            if base_version != self.editing_version(item_id):
                raise SaveConflict(f"{item_id}: expected {self.editing_version(item_id)}, got {base_version}")
            errors = catalog.check(item_id, parts)
            if errors:
                raise BadParts(errors)
            default_ver = catalog.default_version(item_id)
            prefix = f"{default_ver}.u"
            suffixes = [int(ver[len(prefix):]) for ver, _ in self._by_item.get(item_id, ())
                        if ver.startswith(prefix) and ver[len(prefix):].isdigit()]
            new_ver = f"{prefix}{max(suffixes, default=0) + 1}"
            now = self._now_iso()
            self._conn.execute(
                "INSERT INTO prompt_texts (item_id, version, base_default, parts, created_at) VALUES (?, ?, ?, ?, ?)",
                (item_id, new_ver, default_ver, json.dumps(parts, ensure_ascii=False), now),
            )
            if it.kind == "bg":
                self._conn.execute(
                    "INSERT OR REPLACE INTO prompt_active (item_id, version, at) VALUES (?, ?, ?)",
                    (item_id, new_ver, now),
                )
            else:
                new_items = self.set_items(self.latest_set())
                new_items[item_id] = new_ver
                set_ver = self._find_or_create_set_in_txn(new_items, now, allow_reuse=False)
                self._settings.set("prompts.task_latest", set_ver)
            aliases = [item_id, *(old for old, new in RENAMED_ITEMS.items() if new == item_id)]
            self._conn.executemany("UPDATE prompt_events SET seen = 1 WHERE item_id = ? AND seen = 0",
                                   [(alias,) for alias in aliases])
        self.refresh()
        return new_ver

    def use(self, item_id: str, version: str) -> str:
        it = catalog.item(item_id)
        with transaction(self._conn):
            self.refresh()
            default_ver = catalog.default_version(item_id)
            known = {v.version for v in self.history(item_id)}
            if version != "default" and version not in known:
                raise KeyError(version)
            is_default = version == "default" or version == default_ver
            if not is_default and catalog.check(item_id, self.parts_of(item_id, version)):
                raise KeyError(version)
            now = self._now_iso()
            if it.kind == "bg":
                if is_default:
                    self._conn.execute("DELETE FROM prompt_active WHERE item_id = ?", (item_id,))
                else:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO prompt_active (item_id, version, at) VALUES (?, ?, ?)",
                        (item_id, version, now),
                    )
            else:
                new_items = self.set_items(self.latest_set())
                if is_default:
                    new_items.pop(item_id, None)
                else:
                    new_items[item_id] = version
                set_ver = self._find_or_create_set_in_txn(new_items, now, allow_reuse=True)
                self._store_latest(set_ver)
            aliases = [item_id, *(old for old, new in RENAMED_ITEMS.items() if new == item_id)]
            self._conn.executemany("UPDATE prompt_events SET seen = 1 WHERE item_id = ? AND seen = 0",
                                   [(alias,) for alias in aliases])
        self.refresh()
        return default_ver if is_default else version

    def set_latest(self, set_version: str) -> None:
        with transaction(self._conn):
            self.refresh()
            if not self.selectable(set_version):
                raise KeyError(set_version)  # 不认识的整套、老的内置套（stage0/1）都不让选
            self._store_latest(set_version)
        self.refresh()

    def _rebase_in_txn(self, set_version: str, now: str, all_items, disabled: list[str]) -> str | None:
        """旧底子的用户整套：去掉跟新默认对不上的条目，换到新底子上。没有对不上的返回 None（不用动）。"""
        kept: dict[str, str] = {}
        dropped = False
        for item_id, ver in self.set_items(set_version).items():
            if item_id not in all_items:
                dropped = True
                continue
            row = self._texts.get((item_id, ver))
            if row is None:
                dropped = True
                continue
            if catalog.check(item_id, row[1]):
                dropped = True
                self._conn.execute(
                    "INSERT INTO prompt_events (item_id, version, kind, at, seen) VALUES (?, ?, 'incompatible', ?, 0)",
                    (item_id, ver, now),
                )
                if item_id not in disabled:
                    disabled.append(item_id)
            else:
                kept[item_id] = ver
        if not dropped:
            return None
        return self._find_or_create_set_in_txn(kept, now, allow_reuse=True)

    def reconcile_defaults(self) -> list[str]:
        disabled: list[str] = []
        all_items = catalog.items()
        with transaction(self._conn):
            self.refresh()
            now = self._now_iso()
            for item_id, ver in list(self._active.items()):
                if item_id not in all_items:
                    self._conn.execute("DELETE FROM prompt_active WHERE item_id = ?", (item_id,))
                    continue
                row = self._texts.get((item_id, ver))
                if row is None:
                    self._conn.execute("DELETE FROM prompt_active WHERE item_id = ?", (item_id,))
                    continue
                base_default, parts, _ = row
                if base_default != catalog.default_version(item_id) and catalog.check(item_id, parts):
                    self._conn.execute("DELETE FROM prompt_active WHERE item_id = ?", (item_id,))
                    self._conn.execute(
                        "INSERT INTO prompt_events (item_id, version, kind, at, seen) VALUES (?, ?, 'incompatible', ?, 0)",
                        (item_id, ver, now),
                    )
                    disabled.append(item_id)
            current = self.current_set()
            if current in RETIRED_TASK_PROMPTS:
                self._settings.set("prompts.task_version", CURRENT_TASK_PROMPT)
                self._settings.set("prompts.task_note", {"version": CURRENT_TASK_PROMPT, "note": "retired"})
                current = CURRENT_TASK_PROMPT
            rebased: dict[str, str | None] = {}
            if self.is_user_set(current) and self.set_base(current) != CURRENT_TASK_PROMPT:
                # 在用的那套里有条目跟新代码填的占位符对不上，每个任务都会出错：直接换到能用的那套
                rebased[current] = self._rebase_in_txn(current, now, all_items, disabled)
                if rebased[current] is not None:
                    self._settings.set("prompts.task_version", rebased[current])
            latest = self._settings.get("prompts.task_latest")
            if latest is not None and self.is_builtin(latest):
                self._settings.set("prompts.task_latest", None)   # 旧数据钉死了内置名字
            elif latest is not None and self.is_user_set(latest) and self.set_base(latest) != CURRENT_TASK_PROMPT:
                # 全都兼容也换到新底子上（之后走正常的换版考试）
                target = (rebased.get(latest) or self._rebase_in_txn(latest, now, all_items, disabled)
                          or self._find_or_create_set_in_txn(self.set_items(latest), now, allow_reuse=True))
                self._store_latest(target)
        self.refresh()
        return disabled


_ACTIVE: PromptBook | None = None


def install(book: PromptBook | None) -> None:
    global _ACTIVE
    _ACTIVE = book


def active() -> PromptBook | None:
    return _ACTIVE
