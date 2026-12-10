"""Stdlib-only O_NOFOLLOW file helpers shared by sandboxed file_helper and host writeback."""
from __future__ import annotations

import errno
import os
import secrets
import stat
from pathlib import Path

DEFAULT_MAX_BYTES = 16 * 1024 * 1024
_CHUNK = 65536
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class FileTooLargeError(OSError):
    """Raised when a file exceeds the allowed byte limit."""


def validate_rel(rel: str) -> list[str]:
    """Validate and split a relative POSIX path, refusing traversal or empty segments."""
    if not rel or "\\" in rel or rel.startswith("/"):
        raise PermissionError("路径里有符号链接或越界片段，不跟随")
    parts = rel.split("/")
    if not parts or any(p in ("", ".", "..") for p in parts):
        raise PermissionError("路径里有符号链接或越界片段，不跟随")
    return parts


def open_parent_read(root: Path | str, dirs: list[str]) -> int:
    """Open parent directory fd walking segments with O_NOFOLLOW."""
    try:
        fd = os.open(os.fspath(root), _DIR_FLAGS)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise PermissionError("路径里有符号链接，不跟随") from exc
        raise
    try:
        for seg in dirs:
            try:
                nxt = os.open(seg, _DIR_FLAGS, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise PermissionError("路径里有符号链接，不跟随") from exc
                raise
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_parent_write(root: Path | str, dirs: list[str], dir_mode: int = 0o755) -> int:
    """Open or create parent directory hierarchy without following symlinks."""
    try:
        fd = os.open(os.fspath(root), _DIR_FLAGS)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise PermissionError("路径里有符号链接，不跟随") from exc
        raise
    try:
        for seg in dirs:
            try:
                nxt = os.open(seg, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                try:
                    os.mkdir(seg, dir_mode, dir_fd=fd)
                except FileExistsError:
                    pass
                try:
                    nxt = os.open(seg, _DIR_FLAGS, dir_fd=fd)
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise PermissionError("路径里有符号链接，不跟随") from exc
                    raise
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise PermissionError("路径里有符号链接，不跟随") from exc
                raise
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def nofollow_read(root: Path | str, rel: str, max_bytes: int = DEFAULT_MAX_BYTES) -> bytes | None:
    """Read regular file without following symlinks; return None if missing, raise PermissionError on symlink."""
    parts = validate_rel(rel)
    *dirs, last = parts
    try:
        dir_fd = open_parent_read(root, dirs)
    except FileNotFoundError:
        return None
    try:
        try:
            ffd = os.open(last, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise PermissionError("路径里有符号链接，不跟随") from exc
            raise
        try:
            st = os.fstat(ffd)
            if not stat.S_ISREG(st.st_mode):
                raise IsADirectoryError(rel)
            if st.st_size > max_bytes:
                raise FileTooLargeError(f"{rel}: over {max_bytes} bytes")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = os.read(ffd, _CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise FileTooLargeError(f"{rel}: over {max_bytes} bytes")
                chunks.append(chunk)
            return b"".join(chunks)
        finally:
            os.close(ffd)
    finally:
        os.close(dir_fd)


def nofollow_write(
    root: Path | str,
    rel: str,
    data: bytes,
    *,
    dir_mode: int = 0o755,
    file_mode: int = 0o644,
) -> None:
    """Atomically write a regular file via O_NOFOLLOW temp file and same-directory rename."""
    parts = validate_rel(rel)
    *dirs, last = parts
    dir_fd = open_parent_write(root, dirs, dir_mode=dir_mode)
    try:
        try:
            st = os.lstat(last, dir_fd=dir_fd)
            if stat.S_ISLNK(st.st_mode):
                raise PermissionError("目标文件是符号链接，不跟随")
            if stat.S_ISDIR(st.st_mode):
                raise IsADirectoryError(rel)
        except FileNotFoundError:
            pass

        tmp = f".tmp-{os.getpid()}-{secrets.token_hex(6)}"
        tfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, file_mode, dir_fd=dir_fd)
        renamed = False
        try:
            view = memoryview(data)
            written = 0
            while written < len(view):
                n = os.write(tfd, view[written:])
                if n <= 0:
                    raise OSError("short write")
                written += n
            os.fchmod(tfd, file_mode)
            os.fsync(tfd)
            os.close(tfd)
            tfd = -1
            os.rename(tmp, last, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            renamed = True
        finally:
            if tfd >= 0:
                os.close(tfd)
            if not renamed:
                try:
                    os.unlink(tmp, dir_fd=dir_fd)
                except OSError:
                    pass
    finally:
        os.close(dir_fd)


def nofollow_remove(root: Path | str, rel: str) -> None:
    """Unlink a file without following symlinks in any component; no-op if already absent."""
    parts = validate_rel(rel)
    *dirs, last = parts
    try:
        dir_fd = open_parent_read(root, dirs)
    except FileNotFoundError:
        return
    try:
        try:
            st = os.lstat(last, dir_fd=dir_fd)
        except FileNotFoundError:
            return
        if stat.S_ISLNK(st.st_mode):
            raise PermissionError("目标文件是符号链接，不跟随")
        if stat.S_ISDIR(st.st_mode):
            raise IsADirectoryError(rel)
        try:
            os.unlink(last, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
    finally:
        os.close(dir_fd)


def _rmtree_at_fd(dir_fd: int, name: str) -> None:
    try:
        st = os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise PermissionError("路径里有符号链接，不跟随")
    if stat.S_ISDIR(st.st_mode):
        try:
            sub_fd = os.open(name, _DIR_FLAGS, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise PermissionError("路径里有符号链接，不跟随") from exc
            raise
        try:
            with os.scandir(sub_fd) as it:
                child_names = [e.name for e in it]
            for cname in child_names:
                _rmtree_at_fd(sub_fd, cname)
        finally:
            os.close(sub_fd)
        os.rmdir(name, dir_fd=dir_fd)
    else:
        os.unlink(name, dir_fd=dir_fd)


def nofollow_rmtree(root: Path | str, rel: str) -> None:
    """Recursively remove a file or directory tree under `root` without following any symlink."""
    parts = validate_rel(rel)
    *dirs, last = parts
    try:
        dir_fd = open_parent_read(root, dirs)
    except FileNotFoundError:
        return
    try:
        _rmtree_at_fd(dir_fd, last)
    finally:
        os.close(dir_fd)
