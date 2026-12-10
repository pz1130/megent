"""Full-tree SHA-256 fingerprint for skill packs (does NOT skip home/tmp/sandbox.sb)."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path


def skill_tree_sha256(root: Path) -> str:
    """Hash every directory, regular file, and unfollowed symlink under `root` without skipping any name."""
    digest = hashlib.sha256()

    def _walk(cur: Path, rel_prefix: str) -> None:
        if not cur.exists() and not cur.is_symlink():
            return
        with os.scandir(cur) as it:
            entries = sorted(it, key=lambda e: e.name)
        for entry in entries:
            rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
            if entry.is_symlink():
                target = os.readlink(entry.path)
                digest.update(f"L{rel}\0{target}\n".encode("utf-8"))
            elif entry.is_dir(follow_symlinks=False):
                digest.update(f"D{rel}\n".encode("utf-8"))
                _walk(Path(entry.path), rel)
            elif entry.is_file(follow_symlinks=False):
                f_hash = hashlib.sha256()
                with open(entry.path, "rb") as fh:
                    while chunk := fh.read(65536):
                        f_hash.update(chunk)
                digest.update(f"F{rel}\0{f_hash.hexdigest()}\n".encode("utf-8"))

    _walk(root, "")
    return digest.hexdigest()
