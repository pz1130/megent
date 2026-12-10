"""每日快照与恢复（第 2.5 节"每日快照""恢复"；第 8.11 节"忘掉清单"）。
快照只拷数据库（SQLite 备份 API，WAL 下也能和写入并行）；忘掉清单在库外，不进快照。
恢复：先在快照副本里开启隔离，再换上副本，按忘掉清单补做，重建三份全文索引，最后解除隔离。
中途崩溃时 system.quarantine 还是真，控制服务启动时由 finish_quarantine 补完后几步。
"""
from __future__ import annotations
import asyncio
import json
import logging
import os
import sqlite3
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from megent.db import SCHEMA_VERSION, SchemaTooNew, connect, migrate
from megent.logs import log_event
from megent.memory.forget import Forgetter
from megent.memory.index import IndexWorker
from megent.paths import Paths
from megent.settings import Settings
log = logging.getLogger("megent.backup")
SNAPSHOT_KEEP = 7
SNAPSHOT_EVERY_S = 86400
BEFORE_RESTORE_KEEP_S = 7 * 86400          # 恢复前另存的库留 7 天（同第 2.5 节升级后的旧库）
_PREFIX = "megent-"
_STAMP = "%Y%m%d-%H%M%S"
_BEFORE = "megent.db.before-restore-"
@dataclass(frozen=True)
class SnapshotInfo:
    path: Path
    taken_at: str
    schema: int
    memory_records: int
    tasks: int
class ServiceRunning(Exception):
    """控制服务还在跑（拿着单实例锁）：不能恢复。"""
class BadSnapshot(Exception):
    """快照文件打不开或没通过完整性检查：现在的库原样不动。"""
@dataclass(frozen=True)
class RestoreReport:
    before_copy: Path
    reapplied: int
def _stamp(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime(_STAMP)
def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
def _parse_stamp(s: str) -> float | None:
    try:
        return datetime.strptime(s, _STAMP).replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None
def _parse_iso(s: str) -> float | None:
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None
def _copy_db(src: sqlite3.Connection, dest_path: Path) -> None:
    """用备份 API 把 src 整份拷成 dest_path（自成一体的单个文件：journal_mode=DELETE），权限 0600。"""
    tmp = dest_path.with_name(dest_path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    dest = sqlite3.connect(tmp, isolation_level=None)
    try:
        src.backup(dest)
        dest.execute("PRAGMA journal_mode=DELETE")
    finally:
        dest.close()
    os.chmod(tmp, 0o600)
    os.replace(tmp, dest_path)
def _remove_db_files(path: Path) -> None:
    for p in (path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm"),
              path.with_name(path.name + "-journal")):
        p.unlink(missing_ok=True)
class Snapshots:
    def __init__(self, paths: Paths, conn: sqlite3.Connection, clock: Callable[[], float] = time.time) -> None:
        self._paths = paths
        self._conn = conn
        self._clock = clock
    @property
    def _dir(self) -> Path:
        return self._paths.snapshots_dir
    def take(self) -> SnapshotInfo:
        now = self._clock()
        self._dir.mkdir(parents=True, exist_ok=True)
        path = self._dir / f"{_PREFIX}{_stamp(now)}.db"
        _copy_db(self._conn, path)
        snap = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            schema = snap.execute("PRAGMA user_version").fetchone()[0]
            memory_records = self._count(snap, "SELECT count(*) FROM memory_records")
            by_state = dict(snap.execute("SELECT state, count(*) FROM tasks GROUP BY state").fetchall()) \
                if self._has_table(snap, "tasks") else {}
        finally:
            snap.close()
        meta = {"taken_at": _iso(now), "schema": schema, "memory_records": memory_records,
                "tasks": {"total": sum(by_state.values()), "by_state": by_state}}
        meta_path = path.with_suffix(".json")
        meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        os.chmod(meta_path, 0o600)
        self._prune()
        self._prune_before_copies(now)
        info = SnapshotInfo(path, meta["taken_at"], schema, memory_records, meta["tasks"]["total"])
        log_event(log, "snapshot.taken", file=path.name, schema=schema, memory_records=memory_records,
                  tasks=info.tasks)
        return info
    @staticmethod
    def _has_table(c: sqlite3.Connection, name: str) -> bool:
        return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None
    def _count(self, c: sqlite3.Connection, sql: str) -> int:
        try:
            return c.execute(sql).fetchone()[0]
        except sqlite3.OperationalError:     # 很旧的库里还没有这张表
            return 0
    def _files(self) -> list[Path]:
        """本目录里的快照 .db，新的在前（文件名里的 UTC 时间可以直接按字符串排）。"""
        out = [p for p in self._dir.glob(f"{_PREFIX}*.db")
               if _parse_stamp(p.stem[len(_PREFIX):]) is not None]
        return sorted(out, key=lambda p: p.name, reverse=True)
    def list(self) -> list[SnapshotInfo]:
        infos = []
        for p in self._files():
            try:
                meta = json.loads(p.with_suffix(".json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                meta = {}
            t = _parse_stamp(p.stem[len(_PREFIX):])
            tasks = meta.get("tasks")
            infos.append(SnapshotInfo(
                path=p, taken_at=meta.get("taken_at") or _iso(t), schema=int(meta.get("schema", 0)),
                memory_records=int(meta.get("memory_records", 0)),
                tasks=int(tasks.get("total", 0)) if isinstance(tasks, dict) else int(tasks or 0)))
        return infos
    def due(self) -> bool:
        files = self._files()
        if not files:
            return True
        last = _parse_stamp(files[0].stem[len(_PREFIX):])
        return last is None or self._clock() - last >= SNAPSHOT_EVERY_S
    def _prune(self) -> None:
        for p in self._files()[SNAPSHOT_KEEP:]:
            _remove_db_files(p)
            p.with_suffix(".json").unlink(missing_ok=True)
            log_event(log, "snapshot.pruned", file=p.name)
    def _prune_before_copies(self, now: float) -> None:
        for p in self._paths.home.glob(f"{_BEFORE}*"):
            t = _parse_stamp(p.name[len(_BEFORE):])
            if t is not None and now - t >= BEFORE_RESTORE_KEEP_S:
                _remove_db_files(p)
                log_event(log, "restore.before_copy_pruned", file=p.name)
    async def run_forever(self, poll_s: float = 600.0, *, after_snapshot: Callable[[], object] | None = None) -> None:
        while True:
            try:
                if self.due():
                    self.take()
                    if after_snapshot is not None:
                        after_snapshot()
            except Exception as e:
                log_event(log, "snapshot.failed", error=type(e).__name__)
            await asyncio.sleep(poll_s)
def _check_snapshot(snapshot: Path) -> None:
    """覆盖之前先看快照能不能用：打得开、完整、格式不比这份程序新。"""
    if not snapshot.is_file():
        raise BadSnapshot(f"not a file: {snapshot}")
    try:
        c = sqlite3.connect(f"{snapshot.resolve().as_uri()}?mode=ro", uri=True)
        try:
            ok = c.execute("PRAGMA quick_check").fetchone()[0]
            version = c.execute("PRAGMA user_version").fetchone()[0]
        finally:
            c.close()
    except sqlite3.DatabaseError as e:
        raise BadSnapshot(f"{snapshot.name}: {type(e).__name__}") from e
    if ok != "ok":
        raise BadSnapshot(f"{snapshot.name}: quick_check failed")
    if version > SCHEMA_VERSION:
        raise SchemaTooNew(f"snapshot schema {version} is newer than supported {SCHEMA_VERSION}")
def _redo(forgetter: Forgetter, index: IndexWorker, settings: Settings) -> int:
    """恢复的第 5–7 步：补做忘掉、重建索引、离开隔离。"""
    n = forgetter.reapply()
    forgetter.cleanup_exports()
    index.rebuild_all()
    settings.set("system.quarantine", False)
    return n
def restore(paths: Paths, snapshot: Path, make_forgetter: Callable[[sqlite3.Connection], Forgetter],
            make_index: Callable[[sqlite3.Connection], IndexWorker]) -> RestoreReport:
    from megent.control.service import InstanceLock   # 函数里导入：控制服务启动时也要导入本模块
    # 1. 服务还在跑就不做。拿着单实例锁做完，免得中途有服务起来。
    lock = InstanceLock(paths.lock_file)
    if not lock.acquire():
        raise ServiceRunning(str(paths.lock_file))
    try:
        snapshot = Path(snapshot)
        _check_snapshot(snapshot)
        # 2. 留一份现在的库
        before = paths.home / f"{_BEFORE}{_stamp(time.time())}"
        cur = connect(paths.db)
        try:
            _copy_db(cur, before)
        finally:
            cur.close()
        # 3. 隔离标志跟随 SQLite 备份事务一起提交。中断时当前库或恢复后的隔离库至少有一个完整可读。
        with tempfile.TemporaryDirectory(prefix="restore-", dir=paths.home) as stage:
            staged = connect(Path(stage) / "snapshot.db")
            try:
                src = sqlite3.connect(f"{snapshot.resolve().as_uri()}?mode=ro", uri=True)
                try:
                    src.backup(staged)
                finally:
                    src.close()
                migrate(staged)
                Settings(staged).set("system.quarantine", True)
                dest = connect(paths.db)
                try:
                    staged.backup(dest)
                finally:
                    dest.close()
            finally:
                staged.close()
        log_event(log, "restore.replaced", snapshot=snapshot.name, before_copy=before.name)
        # 4–7.
        conn = connect(paths.db)
        try:
            settings = Settings(conn)
            n = _redo(make_forgetter(conn), make_index(conn), settings)
        finally:
            conn.close()
        log_event(log, "restore.done", snapshot=snapshot.name, reapplied=n)
        return RestoreReport(before_copy=before, reapplied=n)
    finally:
        lock.release()
def finish_quarantine(conn: sqlite3.Connection, forgetter: Forgetter, index: IndexWorker,
                      settings: Settings) -> bool:
    """控制服务启动时调：上次恢复做到一半（system.quarantine 为真）就补完，返回是否补了。"""
    if settings.get("system.quarantine") is not True:
        return False
    n = _redo(forgetter, index, settings)
    log_event(log, "restore.finished_on_start", reapplied=n)
    return True
