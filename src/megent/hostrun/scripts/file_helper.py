"""Stdlib-only no-follow file read/write helper executed inside sandbox-exec."""

from __future__ import annotations

import errno
import importlib.util
import os
import sys

DEFAULT_MAX_BYTES = 16 * 1024 * 1024
EXIT_NOT_FOUND = 3
EXIT_SYMLINK = 4
EXIT_TOO_LARGE = 5


def _load_nofollow():
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "nofollow.py")
    spec = importlib.util.spec_from_file_location("megent_hostrun_nofollow", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_nf = _load_nofollow()


def _do_read(root: str, rel: str, max_bytes: int) -> int:
    data = _nf.nofollow_read(root, rel, max_bytes)
    if data is None:
        return EXIT_NOT_FOUND
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
    return 0


def _do_write(root: str, rel: str, max_bytes: int) -> int:
    data = sys.stdin.buffer.read(max_bytes + 1)
    if len(data) > max_bytes:
        return EXIT_TOO_LARGE
    _nf.nofollow_write(root, rel, data, dir_mode=0o700, file_mode=0o600)
    return 0


def main(argv: list[str]) -> int:
    if len(argv) not in (4, 5):
        return 2
    op, root, rel = argv[1], argv[2], argv[3]
    max_bytes = int(argv[4]) if len(argv) == 5 else DEFAULT_MAX_BYTES
    try:
        if op == "read":
            return _do_read(root, rel, max_bytes)
        if op == "write":
            return _do_write(root, rel, max_bytes)
        return 2
    except _nf.FileTooLargeError:
        return EXIT_TOO_LARGE
    except PermissionError:
        return EXIT_SYMLINK
    except IsADirectoryError:
        return 2
    except FileNotFoundError:
        return EXIT_NOT_FOUND
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            return EXIT_SYMLINK
        if exc.errno == errno.ENOENT:
            return EXIT_NOT_FOUND
        sys.stderr.write(f"{exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
