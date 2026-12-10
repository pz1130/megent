"""浏览器下载记账、按文件出生时间定归属、清理与安全拷贝进工作目录（设计 §5.7）。"""
from __future__ import annotations

import errno
import os
import secrets
import sqlite3
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from megent.computer.hold import ComputerHold
from megent.db import transaction
from megent.harness.limits import COMPUTER_DL_KEEP_DAYS, COMPUTER_FETCH_MAX_BYTES
from megent.hostrun.nofollow import FileTooLargeError, open_parent_write, validate_rel
from megent.paths import Paths

PARTIAL_SUFFIXES: tuple[str, ...] = (".crdownload", ".download", ".part")
_CHUNK = 65536


@dataclass(frozen=True)
class FileIdentity:
    device: int
    inode: int
    creation: str

    @classmethod
    def from_stat(cls, st: os.stat_result) -> FileIdentity | None:
        if not stat.S_ISREG(st.st_mode):
            return None
        birth_ns = getattr(st, "st_birthtime_ns", None)
        birth = getattr(st, "st_birthtime", None)
        if birth_ns is not None:
            return cls(st.st_dev, st.st_ino, str(birth_ns))
        if birth is not None:
            return cls(st.st_dev, st.st_ino, float(birth).hex())
        return None


def _is_complete(name: str) -> bool:
    return not name.lower().endswith(PARTIAL_SUFFIXES)


class DownloadLedger:
    def __init__(
        self,
        conn: sqlite3.Connection,
        paths: Paths,
        hold: ComputerHold,
        clock: Callable[[], float] = time.time,
        birth: Callable[[Path], float] | None = None,
    ) -> None:
        self._conn = conn
        self._paths = paths
        self._hold = hold
        self._clock = clock
        self._birth = birth

    def _now_iso(self) -> str:
        return datetime.fromtimestamp(float(self._clock()), timezone.utc).isoformat()

    def _drawer_for_dir(self, directory: str) -> str | None:
        try:
            target = Path(directory).resolve()
        except OSError:
            return None
        for drawer in ("work", "personal"):
            if self._paths.downloads_dir(drawer).resolve() == target:
                return drawer
        return None

    def on_file(self, directory: str, name: str, inode: int) -> None:
        if not name or name.startswith(".") or "/" in name or "\\" in name:
            return
        drawer = self._drawer_for_dir(directory)
        if drawer is None:
            return
        self._seen(drawer, name, int(inode))

    def scan(self, drawer: str) -> None:
        d = self._paths.downloads_dir(drawer)
        if not d.is_dir():
            return
        try:
            entries = list(os.scandir(d))
        except OSError:
            return
        for entry in entries:
            if entry.name.startswith("."):
                continue
            try:
                st = os.lstat(entry.path)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            self._seen(drawer, entry.name, int(st.st_ino), st)

    def _seen(self, drawer: str, name: str, inode: int, st: os.stat_result | None = None) -> None:
        path = self._paths.downloads_dir(drawer) / name
        try:
            st = st if st is not None else os.lstat(path)
            if st.st_ino != inode or not stat.S_ISREG(st.st_mode):
                return
            identity = FileIdentity.from_stat(st)
            born = self._birth(path) if self._birth is not None else getattr(st, "st_birthtime", None)
        except OSError:
            return
        complete = int(_is_complete(name))
        device = identity.device if identity else None
        creation = identity.creation if identity else None
        with transaction(self._conn):
            prior = self._conn.execute(
                "SELECT device, creation FROM computer_downloads WHERE drawer=? AND inode=?",
                (drawer, inode),
            ).fetchone()
            if prior is not None and identity is not None and prior == (device, creation):
                self._conn.execute(
                    "UPDATE computer_downloads SET name=?, complete=? WHERE drawer=? AND inode=?",
                    (name, complete, drawer, inode),
                )
                return
            owner = None
            legacy = prior is not None and (prior[0] is None or prior[1] is None)
            if identity is not None and born is not None and not legacy:
                holder, unclear = self._hold.holder_at(drawer, float(born))
                if not unclear:
                    owner = holder
            self._conn.execute(
                "INSERT INTO computer_downloads (drawer, inode, name, task_id, complete, seen_at, device, creation) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (drawer, inode) DO UPDATE SET name=excluded.name, task_id=excluded.task_id, "
                "complete=excluded.complete, seen_at=excluded.seen_at, fetched_at=NULL, "
                "device=excluded.device, creation=excluded.creation",
                (drawer, inode, name, owner, complete, self._now_iso(), device, creation),
            )

    def _recorded_file(self, drawer: str, name: str, inode: int, device: int | None,
                       creation: str | None) -> tuple[Path, os.stat_result] | None:
        path = self._paths.downloads_dir(drawer) / name
        try:
            st = os.lstat(path)
        except OSError:
            return None
        if device is None or creation is None or FileIdentity.from_stat(st) != FileIdentity(device, inode, creation):
            return None
        return path, st

    def owned(self, task_id: str) -> list[str]:
        rows = self._conn.execute(
            "SELECT drawer, name, inode, device, creation FROM computer_downloads "
            "WHERE task_id=? AND complete=1 ORDER BY seen_at ASC, name ASC",
            (task_id,),
        )
        return [row[1] for row in rows if self._recorded_file(*row)]

    def fetch(self, task_id: str, name: str) -> Path | None:
        rows = self._conn.execute(
            "SELECT drawer, name, inode, device, creation FROM computer_downloads "
            "WHERE task_id=? AND name=? AND complete=1",
            (task_id, name),
        ).fetchall()
        for row in rows:
            recorded = self._recorded_file(*row)
            if recorded is None:
                continue
            path, st = recorded
            if st.st_size > COMPUTER_FETCH_MAX_BYTES:
                raise FileTooLargeError(name)
            with transaction(self._conn):
                self._conn.execute(
                    "UPDATE computer_downloads SET fetched_at=? WHERE drawer=? AND inode=?",
                    (self._now_iso(), row[0], row[2]),
                )
            return path
        return None

    def source_identity(self, task_id: str, name: str, path: Path) -> FileIdentity:
        """Resolve the owned file identity to pin when opening the source for copying."""
        rows = self._conn.execute(
            "SELECT drawer, name, inode, device, creation FROM computer_downloads "
            "WHERE task_id=? AND name=? AND complete=1",
            (task_id, name),
        )
        for row in rows:
            recorded = self._recorded_file(*row)
            if recorded is not None and recorded[0] == path:
                return FileIdentity(device=row[3], inode=row[2], creation=row[4])
        raise PermissionError("download no longer belongs to the task")

    def orphans(self) -> list[tuple[str, str]]:
        rows = self._conn.execute(
            "SELECT drawer, name, inode, device, creation FROM computer_downloads "
            "WHERE task_id IS NULL ORDER BY seen_at ASC, drawer ASC, name ASC"
        )
        return [(row[0], row[1]) for row in rows if self._recorded_file(*row)]

    def sweep(self) -> int:
        cutoff_ts = float(self._clock()) - COMPUTER_DL_KEEP_DAYS * 86400
        rows = self._conn.execute(
            "SELECT drawer, name, inode, device, creation, seen_at FROM computer_downloads"
        ).fetchall()
        removed = 0
        with transaction(self._conn):
            for drawer, name, inode, device, creation, seen_at in rows:
                try:
                    ts = datetime.fromisoformat(seen_at).timestamp()
                except ValueError:
                    continue
                if ts >= cutoff_ts:
                    continue
                recorded = self._recorded_file(drawer, name, inode, device, creation)
                try:
                    if recorded is not None:
                        os.unlink(recorded[0])
                except OSError:
                    pass
                self._conn.execute(
                    "DELETE FROM computer_downloads WHERE drawer=? AND inode=?",
                    (drawer, inode),
                )
                removed += 1
        return removed


def place_in_workdir(
    work: Path,
    subdir: str,
    name: str,
    src: Path,
    max_bytes: int = COMPUTER_FETCH_MAX_BYTES,
    *, expected_identity: FileIdentity | None = None,
) -> str:
    """把下载文件安全复制进工作目录的子目录，重名加 (2)..(99)，绝不覆盖或跟随符号链接。"""
    name_parts = validate_rel(name)
    if len(name_parts) != 1:
        raise PermissionError("文件名不能带路径分隔符")
    sub_parts = validate_rel(subdir)

    try:
        src_fd = os.open(os.fspath(src), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise PermissionError("源文件是符号链接，不跟随") from exc
        raise

    dir_fd = -1
    tmp_name = f".tmp-{secrets.token_hex(8)}"
    tmp_created = False
    try:
        st = os.fstat(src_fd)
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError("源文件不是普通文件")
        if expected_identity is not None and FileIdentity.from_stat(st) != expected_identity:
            raise PermissionError("download was replaced before copying")
        if st.st_size > max_bytes:
            raise FileTooLargeError(f"file exceeds {max_bytes} bytes")

        dir_fd = open_parent_write(work, sub_parts)
        tmp_fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=dir_fd,
        )
        tmp_created = True
        try:
            total = 0
            while True:
                chunk = os.read(src_fd, _CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise FileTooLargeError(f"file exceeds {max_bytes} bytes")
                os.write(tmp_fd, chunk)
        finally:
            os.close(tmp_fd)

        p = Path(name)
        stem, suffix = p.stem, p.suffix
        candidates = [name] + [f"{stem} ({i}){suffix}" for i in range(2, 100)]
        for cand in candidates:
            try:
                os.link(tmp_name, cand, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
            except FileExistsError:
                continue
            os.unlink(tmp_name, dir_fd=dir_fd)
            tmp_created = False
            return f"{'/'.join(sub_parts)}/{cand}"
        raise FileExistsError(f"too many duplicate files for {name}")
    finally:
        os.close(src_fd)
        if dir_fd >= 0:
            if tmp_created:
                try:
                    os.unlink(tmp_name, dir_fd=dir_fd)
                except OSError:
                    pass
            os.close(dir_fd)
