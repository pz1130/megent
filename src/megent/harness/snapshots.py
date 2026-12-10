"""任务工作目录的快照与撤回（第 7.11 节）。

内容按 sha256 存一份（file_snapshots_root/blobs/<前两位>/<sha256>，0600，目录 0700），清单记进
file_snapshots：{相对路径: [sha256, 大小, 修改时间纳秒]}。三种快照：
  start        这次任务开始之前（附件已经在里面），撤回就是恢复成它
  before_tool  改文件的工具执行之前
  before_undo  撤回之前（不管和上一份一不一样都记），"恢复撤回前的样子"就是恢复成它
扫目录时跳过 .megent/ 和符号链接；恢复时只动普通文件，不跟着符号链接写到工作目录外面。
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import logging
import os
import stat
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from typing import BinaryIO
from datetime import datetime, timezone
from pathlib import Path

from megent.db import transaction
from megent.harness.limits import SNAPSHOT_KEEP_DAYS
from megent.logs import log_event
from megent.tasks.store import TERMINAL

log = logging.getLogger("megent.snapshots")

MUTATING_TOOLS = frozenset({"Write", "Edit", "Bash", "MailSaveAttachment"})
REASONS = ("start", "before_tool", "before_undo")
_INTERNAL = ".megent"
_CHUNK = 1 << 20
_RESTORE_PREFIX = ".megent-restore-"

Manifest = dict[str, list]      # 相对路径 -> [sha256, 大小, 修改时间纳秒]


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _hash(src: BinaryIO) -> str:
    h = hashlib.sha256()
    while chunk := src.read(_CHUNK):
        h.update(chunk)
    return h.hexdigest()


def _content(manifest: Manifest) -> dict[str, str]:
    return {rel: v[0] for rel, v in manifest.items()}


# 扫的时候工作目录里的东西随时可能被容器换掉（before_tool 时容器还活着）：全程用目录的文件描述符往下走，
# 每一级都 O_NOFOLLOW 打开，打开以后再核对和 lstat 看到的是同一个文件，绝不跟着符号链接读到工作目录外面
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
# 打开时遇到这些：东西刚被删掉、换成了符号链接或别的类型——这一份里没有它（只限来源这一侧）
_GONE = (errno.ENOENT, errno.ELOOP, errno.ENOTDIR, errno.ENXIO, errno.EISDIR)


def _open_at(name: str, dir_fd: int, flags: int, seen: os.stat_result) -> int | None:
    """在 dir_fd 下不跟链接地打开 name，核对仍是 lstat 时那个文件；对不上或已经没了返回 None，别的错误照抛。"""
    try:
        fd = os.open(name, flags, dir_fd=dir_fd)
    except OSError as e:
        if e.errno in _GONE:
            return None
        raise
    try:
        st = os.fstat(fd)
    except BaseException:
        os.close(fd)
        raise
    if stat.S_IFMT(st.st_mode) != stat.S_IFMT(seen.st_mode) or (st.st_dev, st.st_ino) != (seen.st_dev, seen.st_ino):
        os.close(fd)
        return None
    return fd


def _names(dfd: int) -> Iterator[str]:
    with os.scandir(dfd) as it:
        names = sorted(e.name for e in it)
    return iter(names)


def _files(root: Path) -> Iterator[tuple[str, int, str, os.stat_result]]:
    """工作目录里的普通文件：(相对路径, 所在目录的 fd, 文件名, lstat)。跳过顶层 .megent/、符号链接，
    不进符号链接的目录。产出的 fd 只在这一步里有效。深度优先、走到哪个子目录才打开它：同时开着的只有
    从根到当前目录这一串 fd（和深度有关，和一层里有几百个子目录无关——node_modules 这类目录不会用光 fd）。"""
    top = os.open(root, _DIR_FLAGS)
    try:
        stack: list[tuple[str, int, Iterator[str]]] = [("", top, _names(top))]
    except BaseException:
        os.close(top)
        raise
    try:
        while stack:
            rel_dir, dfd, names = stack[-1]
            name = next(names, None)
            if name is None:
                stack.pop()
                os.close(dfd)
                continue
            if not rel_dir and name == _INTERNAL:
                continue
            try:
                st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if stat.S_ISDIR(st.st_mode):
                sub = _open_at(name, dfd, _DIR_FLAGS, st)
                if sub is None:
                    continue
                try:
                    stack.append((rel, sub, _names(sub)))
                except BaseException:
                    os.close(sub)
                    raise
            elif stat.S_ISREG(st.st_mode):
                yield rel, dfd, name, st
    finally:
        for _, dfd, _ in stack:
            os.close(dfd)


def _safe_rel(rel: str) -> bool:
    parts = Path(rel).parts
    return bool(parts) and not Path(rel).is_absolute() and ".." not in parts and parts[0] != _INTERNAL


def _real_parent(root: Path, rel: str, create: bool) -> Path | None:
    """rel 的上级目录：每一级都必须是真目录（不是符号链接、不是文件）；create 时缺的按需建。不行返回 None。"""
    cur = root
    for part in Path(rel).parts[:-1]:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            if not create:
                return None
            os.mkdir(cur)
            continue
        if not stat.S_ISDIR(st.st_mode):
            return None
    return cur


class FileSnapshots:
    def __init__(self, conn, paths, clock: Callable[[], float] = time.time) -> None:
        self._conn, self._paths, self._clock = conn, paths, clock
        self.restoring: set[str] = set()      # 正在撤回/恢复撤回的任务：调度跳过它们，命令回 undo.finishing

    # ---- 位置 ----

    def _blobs(self) -> Path:
        return Path(self._paths.file_snapshots_root) / "blobs"

    def _blob(self, sha: str) -> Path:
        return self._blobs() / sha[:2] / sha

    def _work(self, task_id: str) -> Path:
        return self._paths.task_dirs(task_id).work

    @staticmethod
    def _mkdir_private(d: Path) -> None:
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)

    # ---- 读清单 ----

    def _row(self, task_id: str, reason: str | None, first: bool) -> Manifest | None:
        where, params = "task_id=?", [task_id]
        if reason is not None:
            where += " AND reason=?"
            params.append(reason)
        r = self._conn.execute(f"SELECT manifest FROM file_snapshots WHERE {where} "
                               f"ORDER BY seq {'ASC' if first else 'DESC'} LIMIT 1", params).fetchone()
        return json.loads(r[0]) if r is not None else None

    def _latest(self, task_id: str) -> Manifest:
        return self._row(task_id, None, first=False) or {}

    def _first(self, task_id: str, reason: str) -> Manifest:
        return self._row(task_id, reason, first=True) or {}

    def has_start(self, task_id: str) -> bool:
        return self._conn.execute("SELECT 1 FROM file_snapshots WHERE task_id=? AND reason='start' LIMIT 1",
                                  (task_id,)).fetchone() is not None

    def last_undone(self) -> str | None:
        """最近一次撤回的那个任务（最新一份 before_undo 所属的任务）。"""
        r = self._conn.execute("SELECT task_id FROM file_snapshots WHERE reason='before_undo' "
                               "ORDER BY id DESC LIMIT 1").fetchone()
        return r[0] if r is not None else None

    # ---- 拍 ----

    def _store(self, src: BinaryIO) -> str:
        """边读边算哈希边写进临时文件，再按哈希改名：内容文件的名字一定和内容对得上；已有就丢掉临时文件。"""
        blobs = self._blobs()
        self._mkdir_private(blobs)
        tmp = blobs / f".tmp-{uuid.uuid4().hex}"
        h = hashlib.sha256()
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as out:
                while chunk := src.read(_CHUNK):
                    h.update(chunk)
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            sha = h.hexdigest()
            target = self._blob(sha)
            if target.is_file():
                tmp.unlink()
            else:
                self._mkdir_private(target.parent)
                os.replace(tmp, target)
            return sha
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def _scan(self, task_id: str, store: bool = False) -> Manifest:
        """扫一遍工作目录算清单。大小和修改时间都和最新一份清单一样的文件照抄哈希；store 时把新内容存进 blobs/。
        不记清单。只有来源这一侧"刚被删掉、换成了别的东西"才跳过那个文件；存内容出错（磁盘满、没权限……）
        照抛，这一份整份作废——残缺的清单会让撤回把漏掉的文件当成多出来的删掉。"""
        prev = self._latest(task_id)
        out: Manifest = {}
        with contextlib.closing(_files(self._work(task_id))) as files:   # 中途出错也马上关掉目录的 fd
            for rel, dfd, name, st in files:
                self._scan_one(task_id, prev, out, store, rel, dfd, name, st)
        return out

    def _scan_one(self, task_id: str, prev: Manifest, out: Manifest, store: bool, rel: str, dfd: int, name: str,
                  st: os.stat_result) -> None:
        """一个文件：照抄上一份的哈希，或者在 dfd 下不跟链接地打开、核对以后算哈希（store 时存内容）。"""
        old = prev.get(rel)
        if old and old[1] == st.st_size and old[2] == st.st_mtime_ns and \
                (not store or self._blob(old[0]).is_file()):
            out[rel] = [old[0], st.st_size, st.st_mtime_ns]
            return
        fd = _open_at(name, dfd, _FILE_FLAGS, st)
        if fd is None:
            log_event(log, "snapshot.file_skipped", task_id=task_id)
            return
        with os.fdopen(fd, "rb") as src:
            sha = self._store(src) if store else _hash(src)
        out[rel] = [sha, st.st_size, st.st_mtime_ns]

    def take(self, task_id: str, reason: str, tool_call_id: int | None = None) -> int | None:
        """拍一份。内容文件先写好，最后在一个事务里记清单那一行。和上一份完全一样就不记、返回 None
        （before_undo 总是记；还没有 start 时 start 也总是记）。"""
        if reason not in REASONS:
            raise ValueError(f"unknown snapshot reason: {reason}")
        manifest = self._scan(task_id, store=True)
        with transaction(self._conn):
            always = reason == "before_undo" or (reason == "start" and not self.has_start(task_id))
            if not always:
                prev = self._row(task_id, None, first=False)
                if prev is not None and prev == manifest:
                    return None
            seq = self._conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM file_snapshots WHERE task_id=?",
                                     (task_id,)).fetchone()[0]
            cur = self._conn.execute(
                "INSERT INTO file_snapshots (task_id, seq, reason, tool_call_id, manifest, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (task_id, seq, reason, tool_call_id,
                 json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                 _iso(self._clock())))
        log_event(log, "snapshot.taken", task_id=task_id, reason=reason, files=len(manifest))
        return cur.lastrowid

    # ---- 撤回、恢复撤回 ----

    def can_undo(self, task_id: str) -> bool:
        if not self.has_start(task_id):
            return False
        return _content(self._scan(task_id)) != _content(self._first(task_id, "start"))

    def undo(self, task_id: str) -> bool:
        if not self.has_start(task_id):
            return False
        start = self._first(task_id, "start")
        if not self._restorable(task_id, start) or _content(self._scan(task_id)) == _content(start):
            return False
        self.take(task_id, "before_undo")
        self._restore(task_id, start)
        log_event(log, "snapshot.undone", task_id=task_id)
        return True

    def redo(self, task_id: str) -> bool:
        before = self._row(task_id, "before_undo", first=False)
        if before is None or not self._restorable(task_id, before):
            return False
        self._restore(task_id, before)
        log_event(log, "snapshot.redone", task_id=task_id)
        return True

    def _restorable(self, task_id: str, manifest: Manifest) -> bool:
        missing = sum(1 for v in manifest.values() if not self._blob(v[0]).is_file())
        if missing:
            log_event(log, "snapshot.blobs_missing", task_id=task_id, missing=missing)
        return not missing

    def _restore(self, task_id: str, target: Manifest) -> None:
        root = self._work(task_id)
        current = self._scan(task_id)
        emptied: set[Path] = set()
        for rel in current:
            if rel in target or not _safe_rel(rel):
                continue
            parent = _real_parent(root, rel, create=False)
            if parent is None:
                continue
            p = parent / Path(rel).name
            try:
                if stat.S_ISREG(os.lstat(p).st_mode):
                    p.unlink()
                    emptied.add(parent)
            except FileNotFoundError:
                pass
        for rel, (sha, _size, mtime_ns) in target.items():
            cur = current.get(rel)
            if cur is not None and cur[0] == sha:
                continue
            if not _safe_rel(rel):
                continue
            self._write_back(task_id, root, rel, sha, mtime_ns)
        for d in sorted(emptied, key=lambda x: len(x.parts), reverse=True):
            while d != root and root in d.parents:
                try:
                    d.rmdir()             # 只删空的；不空就停
                except OSError:
                    break
                d = d.parent

    def _write_back(self, task_id: str, root: Path, rel: str, sha: str, mtime_ns: int) -> None:
        parent = _real_parent(root, rel, create=True)
        dest = parent / Path(rel).name if parent is not None else None
        mode = 0o644
        if dest is not None:
            try:
                st = os.lstat(dest)
                if not stat.S_ISREG(st.st_mode):      # 符号链接、目录：不动
                    dest = None
                else:
                    mode = stat.S_IMODE(st.st_mode)
            except FileNotFoundError:
                pass
        if dest is None:
            log_event(log, "snapshot.restore_skipped", task_id=task_id)
            return
        fd, tmp = tempfile.mkstemp(dir=parent, prefix=_RESTORE_PREFIX)
        try:
            with os.fdopen(fd, "wb") as out, open(self._blob(sha), "rb") as src:
                while chunk := src.read(_CHUNK):
                    out.write(chunk)
                os.fchmod(out.fileno(), mode)
            os.replace(tmp, dest)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        os.utime(dest, ns=(mtime_ns, mtime_ns), follow_symlinks=False)

    # ---- 清理 ----

    def _sweep_blobs(self) -> int:
        """删掉没有任何清单引用的内容文件（含拍到一半留下的临时文件）。在调用方的事务里读引用。"""
        refs = {r[0] for r in self._conn.execute(
            "SELECT DISTINCT json_extract(j.value, '$[0]') FROM file_snapshots s, json_each(s.manifest) j")}
        root = self._blobs()
        if not root.is_dir():
            return 0
        n = 0
        for p in list(root.rglob("*")):
            if p.is_file() and not p.is_symlink() and p.name not in refs:
                p.unlink(missing_ok=True)
                n += 1
        return n

    def prune(self, older_than_days: float = SNAPSHOT_KEEP_DAYS) -> int:
        """删掉更早的清单（还没结束的任务的 start 留着），再删掉没人引用的内容文件。返回删了几份清单。"""
        cutoff = _iso(self._clock() - older_than_days * 86400)
        terminal = [s.value for s in TERMINAL]
        ph = ",".join("?" * len(terminal))
        with transaction(self._conn):
            cur = self._conn.execute(
                "DELETE FROM file_snapshots WHERE created_at < ? AND NOT (reason='start' AND task_id IN "
                f"(SELECT id FROM tasks WHERE state NOT IN ({ph})))", (cutoff, *terminal))
            n = cur.rowcount
            blobs = self._sweep_blobs()
        log_event(log, "snapshot.pruned", manifests=n, blobs=blobs)
        return n

    def drop_task(self, task_id: str) -> None:
        """忘掉连同出处时：这个任务的清单全删，接着删掉不再被引用的内容文件。在忘掉的事务里调，能重复调。"""
        with transaction(self._conn):
            self._conn.execute("DELETE FROM file_snapshots WHERE task_id=?", (task_id,))
            self._sweep_blobs()
