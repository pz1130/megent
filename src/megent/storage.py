"""设置 → 存储：看占了多少空间，清理用不着的任务草稿（JC 2026-11-25）。

清理只删"任务工作文件夹"（做事过程中的草稿和中间文件），而且只删同时满足下面三条的事：
- 这件事已经结束，它所在对话里的事也都结束了；
- 它正式交付过文件（交付的文件另存在 delivered/ 里，永远不清）；
- 它的对话已经从列表里删掉，或者结束已超过 STORAGE_CLEAN_DAYS 天。
没交付过文件的事，工作文件夹一律保留：可能有东西只存在那里。
另外，上线前留的数据库备份（pre-*.db）只保留最近 BACKUP_KEEP 份。
"""
from __future__ import annotations

import shutil
import sqlite3
import time
from datetime import datetime
from pathlib import Path

from megent.paths import Paths
from megent.tasks.store import TERMINAL

STORAGE_CLEAN_DAYS = 90
BACKUP_KEEP = 3
_DB_SUFFIXES = ("", "-wal", "-shm")


def _size(path: Path) -> int:
    try:
        if path.is_symlink():
            return 0
        if path.is_file():
            return path.stat().st_size
        if path.is_dir():
            total = 0
            for p in path.rglob("*"):
                try:
                    if p.is_file() and not p.is_symlink():
                        total += p.stat().st_size
                except OSError:
                    pass
            return total
    except OSError:
        pass
    return 0


def _backups(home: Path) -> list[Path]:
    """上线前留的数据库备份（pre-*.db），新的在前。"""
    files = [p for p in home.glob("pre-*.db") if p.is_file()]
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)


def usage(paths: Paths) -> dict[str, int]:
    """各类数据占的字节数。"""
    home = paths.home
    chats = sum(_size(Path(f"{paths.db}{s}")) for s in _DB_SUFFIXES)
    backups = sum(_size(Path(f"{p}{s}")) for p in _backups(home) for s in _DB_SUFFIXES)
    backups += _size(home / "backups")
    parts = {
        "chats": chats,
        "task_files": _size(paths.tasks_root),
        "delivered": _size(paths.delivered_root),
        "snapshots": _size(paths.snapshots_dir) + _size(paths.file_snapshots_root),
        "backups": backups,
    }
    total = _size(home)
    parts["other"] = max(0, total - sum(parts.values()))
    parts["total"] = total
    return parts


def _ts(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def cleanable_tasks(conn: sqlite3.Connection, paths: Paths, groups: dict[str, list[str]],
                    hidden: set[str], now: float | None = None) -> list[str]:
    """可以清掉工作文件夹的事（见本文件开头的三条）。groups：对话编号 → 这串事的编号。"""
    now = time.time() if now is None else now
    terminal = {s.value for s in TERMINAL}
    state = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT id, state, updated_at FROM tasks")}
    delivered = {r[0] for r in conn.execute("SELECT task_id FROM deliveries WHERE files NOT IN ('[]', '')")}
    out: list[str] = []
    for conv_id, tids in groups.items():
        if any(state.get(t, ("", None))[0] not in terminal for t in tids):
            continue                                   # 这个对话里还有事没结束
        for tid in tids:
            if tid not in delivered or not (paths.tasks_root / tid).is_dir():
                continue
            ended = _ts(state[tid][1])
            old = ended is not None and now - ended >= STORAGE_CLEAN_DAYS * 86400
            if conv_id in hidden or old:
                out.append(tid)
    return out


def clean(paths: Paths, task_ids: list[str]) -> dict[str, int]:
    """清掉 task_ids（先用 cleanable_tasks 选出来）的工作文件夹和多余的旧备份。只碰文件，不碰数据库。
    回 {tasks: 清了几件事的草稿, backups: 删了几份旧备份, freed: 腾出多少字节}。"""
    before = usage(paths)["total"]
    root = paths.tasks_root.resolve()
    n_tasks = 0
    for tid in task_ids:
        d = (paths.tasks_root / tid)
        if d.is_symlink() or d.resolve().parent != root:
            continue
        shutil.rmtree(d, ignore_errors=True)
        n_tasks += 1
    n_backups = 0
    for old in _backups(paths.home)[BACKUP_KEEP:]:
        for s in _DB_SUFFIXES:
            Path(f"{old}{s}").unlink(missing_ok=True)
        n_backups += 1
    return {"tasks": n_tasks, "backups": n_backups, "freed": max(0, before - usage(paths)["total"])}
