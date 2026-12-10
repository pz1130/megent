"""Unredacted outbound execution payloads stored on disk outside the DB."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import time
from pathlib import Path
from typing import Any

from megent.harness.actions import content_sha256
from megent.paths import Paths

_DONE_STATUSES = frozenset({"void", "ok", "failed", "unknown", "self_done", "remedied"})
_STAGING_TTL_S = 3600.0


class PayloadMissing(Exception):
    """Raised when an action's payload file or expected attachment bytes are missing."""


def _safe_child(base: Path, name: str) -> Path:
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise PayloadMissing(f"invalid payload filename: {name!r}")
    dest = base / name
    return dest


def _write_dir(dest: Path, content: dict[str, Any], files: dict[str, bytes] | None = None) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    os.chmod(dest, 0o700)
    payload_file = dest / "payload.json"
    payload_file.write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")
    os.chmod(payload_file, 0o600)
    for name, data in (files or {}).items():
        path = _safe_child(dest, name)
        path.write_bytes(data)
        os.chmod(path, 0o600)


class Payloads:
    """Stores raw execution payloads and attachment bytes per action under outbound_dir."""

    def __init__(self, paths: Paths) -> None:
        self.root = paths.outbound_dir
        self.staging = self.root / ".staging"

    def _dir(self, action_id: int) -> Path:
        return self.root / str(action_id)

    def write(self, action_id: int, content: dict[str, Any], files: dict[str, bytes] | None = None) -> None:
        dest = self._dir(action_id)
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        _write_dir(dest, content, files)

    def stage(self, content: dict[str, Any], files: dict[str, bytes] | None = None) -> Path:
        self.staging.mkdir(parents=True, exist_ok=True)
        os.chmod(self.staging, 0o700)
        dest = self.staging / secrets.token_hex(8)
        _write_dir(dest, content, files)
        return dest

    def promote(self, staged: Path, action_id: int) -> None:
        dest = self._dir(action_id)
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staged, dest)

    def discard(self, staged: Path) -> None:
        shutil.rmtree(staged, ignore_errors=True)

    def read(self, action_id: int) -> dict[str, Any]:
        path = self._dir(action_id) / "payload.json"
        if not path.is_file():
            raise PayloadMissing(f"missing payload for action {action_id}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PayloadMissing(f"unreadable payload for action {action_id}") from exc
        if not isinstance(data, dict):
            raise PayloadMissing(f"invalid payload for action {action_id}")
        return data

    def read_file(self, action_id: int, name: str) -> bytes:
        d = self._dir(action_id)
        path = _safe_child(d, name)
        if not path.is_file():
            raise PayloadMissing(f"missing file {name!r} for action {action_id}")
        try:
            return path.read_bytes()
        except OSError as exc:
            raise PayloadMissing(f"unreadable file {name!r} for action {action_id}") from exc

    def sha256(self, kind: str, action_id: int) -> str:
        content = self.read(action_id)
        d = self._dir(action_id)
        if kind == "mail_send":
            recomputed: list[dict[str, Any]] = []
            for att in content.get("attachments") or []:
                name = str(att["name"])
                path = _safe_child(d, name)
                if not path.is_file():
                    raise PayloadMissing(f"missing attachment {name!r} for action {action_id}")
                raw = path.read_bytes()
                recomputed.append({
                    **att,
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "size": len(raw),
                })
            content = {**content, "attachments": recomputed}
        elif kind == "file_write":
            recomputed_items: list[dict[str, Any]] = []
            for idx, item in enumerate(content.get("items") or []):
                path = _safe_child(d, str(idx))
                if not path.is_file():
                    raise PayloadMissing(f"missing writeback item {idx} for action {action_id}")
                raw = path.read_bytes()
                recomputed_items.append({
                    **item,
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "size": len(raw),
                })
            content = {**content, "items": recomputed_items}
        elif kind == "computer_act":
            crop = _safe_child(d, "crop.png")
            content = {
                **content,
                "shot_sha256": hashlib.sha256(self._must(d, "shot.png", action_id)).hexdigest(),
                "raw_sha256": hashlib.sha256(self._must(d, "raw.png", action_id)).hexdigest(),
                "crop_sha256": hashlib.sha256(self._must(d, "crop.png", action_id)).hexdigest()
                if crop.is_file() else None,
            }
            content.pop("crop2_sha256", None)
            if (d / "crop2.png").is_file():
                content["crop2_sha256"] = hashlib.sha256(self._must(d, "crop2.png", action_id)).hexdigest()
        elif kind == "computer_upload":
            # 上传副本固定叫 upload.bin（载荷目录是扁平的），原文件名在 content["name"]
            # Earlier uploads lack an owner snapshot and cannot pass the executor's screen check.
            if "frame" in content:
                content["raw_sha256"] = hashlib.sha256(self._must(d, "raw.png", action_id)).hexdigest()
            raw = self._must(d, "upload.bin", action_id)
            content = {
                **content,
                "shot_sha256": hashlib.sha256(self._must(d, "shot.png", action_id)).hexdigest(),
                "sha256": hashlib.sha256(raw).hexdigest(),
                "size": len(raw),
            }
        return content_sha256(kind, content)

    @staticmethod
    def _must(d: Path, name: str, action_id: int) -> bytes:
        path = _safe_child(d, name)
        if not path.is_file():
            raise PayloadMissing(f"missing file {name!r} for action {action_id}")
        try:
            return path.read_bytes()
        except OSError as exc:
            raise PayloadMissing(f"unreadable file {name!r} for action {action_id}") from exc

    def drop(self, action_id: int) -> None:
        shutil.rmtree(self._dir(action_id), ignore_errors=True)

    def sweep(self, conn) -> int:
        removed = 0
        if self.root.is_dir():
            for entry in list(self.root.iterdir()):
                if entry.name == ".staging" or not entry.name.isdigit():
                    continue
                aid = int(entry.name)
                row = conn.execute("SELECT status FROM actions WHERE id=?", (aid,)).fetchone()
                if row is None or row[0] in _DONE_STATUSES:
                    shutil.rmtree(entry, ignore_errors=True)
                    removed += 1
        if self.staging.is_dir():
            cutoff = time.time() - _STAGING_TTL_S
            for entry in list(self.staging.iterdir()):
                try:
                    if entry.stat().st_mtime < cutoff:
                        shutil.rmtree(entry, ignore_errors=True)
                        removed += 1
                except OSError:
                    continue
        return removed
