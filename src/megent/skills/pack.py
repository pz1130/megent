"""Skill pack format validation, safe zip extraction, and SKILL.md discovery."""
from __future__ import annotations

import os
import re
import shutil
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from megent.harness.limits import (
    SKILL_DESCRIPTION_MAX,
    SKILL_MAX_BYTES,
    SKILL_MAX_FILES,
    SKILL_NAME_MAX,
)

NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SCRIPT_LANGS = {
    ".py": "Python",
    ".sh": "Shell",
    ".bash": "Shell",
    ".zsh": "Shell",
    ".js": "JavaScript",
    ".mjs": "JavaScript",
    ".ts": "TypeScript",
    ".rb": "Ruby",
    ".applescript": "AppleScript",
    ".swift": "Swift",
}
JUNK = ("__MACOSX/", ".DS_Store")


class PackError(Exception):
    """User-facing validation error for a skill pack."""


@dataclass(frozen=True)
class PackInfo:
    root: Path
    name: str
    description: str
    body: str
    files: list[str]
    has_scripts: bool
    script_langs: list[str]


def _is_junk_rel(rel_posix: str) -> bool:
    parts = [p for p in rel_posix.split("/") if p]
    if not parts:
        return True
    if parts[0] == "__MACOSX":
        return True
    if any(p == ".DS_Store" or p.startswith("._") for p in parts):
        return True
    return False


def split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    normalized = text.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        raise PackError("SKILL.md 开头的说明格式不对")
    lines = normalized.split("\n")
    end_idx: int | None = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        raise PackError("SKILL.md 开头的说明格式不对")
    yaml_text = "\n".join(lines[1:end_idx])
    body = "\n".join(lines[end_idx + 1 :]).lstrip("\n")
    try:
        meta = yaml.safe_load(yaml_text)
    except Exception as exc:
        raise PackError("SKILL.md 开头的说明格式不对") from exc
    if not isinstance(meta, dict):
        raise PackError("SKILL.md 开头的说明格式不对")
    return meta, body


def check_meta(meta: dict[str, Any]) -> tuple[str, str]:
    name = meta.get("name")
    if not isinstance(name, str) or not name or len(name) > SKILL_NAME_MAX or not NAME_RE.match(name):
        raise PackError(f"名字「{name}」不合规：只能用小写字母、数字和连字符，最长 {SKILL_NAME_MAX} 个字")
    desc = meta.get("description")
    if not isinstance(desc, str) or not desc.strip() or len(desc) > SKILL_DESCRIPTION_MAX:
        raise PackError(f"说明不能为空，且最长 {SKILL_DESCRIPTION_MAX} 个字")
    return name, desc.strip()


def check_tree(root: Path, *, max_files: int | None = None, max_bytes: int | None = None) -> None:
    if max_files is None:
        max_files = SKILL_MAX_FILES
    if max_bytes is None:
        max_bytes = SKILL_MAX_BYTES
    file_count = 0
    total_bytes = 0

    def _walk(cur: Path, rel_prefix: str) -> None:
        nonlocal file_count, total_bytes
        with os.scandir(cur) as it:
            entries = sorted(it, key=lambda e: e.name)
        for entry in entries:
            rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
            if _is_junk_rel(rel):
                continue
            if entry.is_symlink():
                raise PackError("包里有快捷方式（链接），不能导入")
            if entry.is_dir(follow_symlinks=False):
                _walk(Path(entry.path), rel)
            elif entry.is_file(follow_symlinks=False):
                file_count += 1
                if file_count > max_files:
                    raise PackError(f"包里文件太多（超过 {max_files} 个）")
                total_bytes += entry.stat(follow_symlinks=False).st_size
                if total_bytes > max_bytes:
                    raise PackError("包太大，超过限制")

    if not root.is_dir():
        raise PackError("不是有效的文件夹")
    _walk(root, "")


def safe_unzip(zip_path: Path, dest: Path, *, max_files: int | None = None, max_bytes: int | None = None) -> None:
    if max_files is None:
        max_files = SKILL_MAX_FILES
    if max_bytes is None:
        max_bytes = SKILL_MAX_BYTES
    if not zipfile.is_zipfile(zip_path):
        raise PackError("不是有效的 zip 压缩包")
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        kept: list[tuple[zipfile.ZipInfo, list[str]]] = []
        file_count = 0
        declared_bytes = 0

        for info in infos:
            raw_name = info.filename.replace("\\", "/")
            if raw_name.startswith("/"):
                raise PackError("压缩包里包含不安全的绝对路径")
            parts = [p for p in raw_name.split("/") if p]
            if any(p == ".." for p in parts):
                raise PackError("压缩包里包含不安全的上级路径")
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise PackError("压缩包里有快捷方式（链接），不能导入")
            if not parts or _is_junk_rel("/".join(parts)):
                continue
            if not info.is_dir():
                file_count += 1
                if file_count > max_files:
                    raise PackError(f"包里文件太多（超过 {max_files} 个）")
                declared_bytes += max(0, int(info.file_size))
                if declared_bytes > max_bytes:
                    raise PackError("包太大，超过限制")
            kept.append((info, parts))

        if not kept:
            raise PackError("压缩包是空的")

        # Strip common single top-level directory if every kept entry sits under it.
        first_segs = {parts[0] for _, parts in kept}
        strip_top = len(first_segs) == 1 and all(len(parts) > 1 or info.is_dir() for info, parts in kept)

        dest.mkdir(parents=True, exist_ok=True)
        dest_resolved = dest.resolve()
        written_bytes = 0
        try:
            for info, parts in kept:
                rel_parts = parts[1:] if strip_top else parts
                if not rel_parts:
                    continue
                target = (dest / Path(*rel_parts)).resolve()
                if target != dest_resolved and not target.is_relative_to(dest_resolved):
                    raise PackError("压缩包路径越界")
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, open(target, "wb") as dst:
                    while True:
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        written_bytes += len(chunk)
                        if written_bytes > max_bytes:
                            raise PackError("包解压后超过大小限制")
                        dst.write(chunk)
        except Exception:
            shutil.rmtree(dest, ignore_errors=True)
            raise


def find_packs(root: Path) -> list[PackInfo]:
    check_tree(root)
    pack_roots: list[Path] = []

    def _find_skill_dirs(cur: Path, rel_prefix: str) -> None:
        with os.scandir(cur) as it:
            entries = sorted(it, key=lambda e: e.name)
        has_skill_md = any(e.is_file(follow_symlinks=False) and e.name == "SKILL.md" for e in entries)
        if has_skill_md:
            pack_roots.append(cur)
        for entry in entries:
            rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
            if _is_junk_rel(rel):
                continue
            if entry.is_dir(follow_symlinks=False):
                _find_skill_dirs(Path(entry.path), rel)

    _find_skill_dirs(root, "")
    if not pack_roots:
        raise PackError("没找到 SKILL.md")

    pack_root_set = {p.resolve() for p in pack_roots}
    packs: list[PackInfo] = []
    for pr in sorted(pack_roots):
        pr_resolved = pr.resolve()
        skill_md = pr / "SKILL.md"
        try:
            text = skill_md.read_text(encoding="utf-8")
        except Exception as exc:
            raise PackError("无法读取 SKILL.md") from exc
        meta, body = split_frontmatter(text)
        name, description = check_meta(meta)

        files: list[str] = []
        langs: set[str] = set()

        def _collect(cur: Path, rel_prefix: str) -> None:
            with os.scandir(cur) as it:
                entries = sorted(it, key=lambda e: e.name)
            for entry in entries:
                rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
                if _is_junk_rel(rel):
                    continue
                ep = Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    if ep.resolve() in pack_root_set and ep.resolve() != pr_resolved:
                        continue
                    _collect(ep, rel)
                elif entry.is_file(follow_symlinks=False):
                    files.append(rel)
                    ext = Path(entry.name).suffix.lower()
                    if ext in SCRIPT_LANGS:
                        langs.add(SCRIPT_LANGS[ext])

        _collect(pr, "")
        files.sort()
        sorted_langs = sorted(langs)
        packs.append(
            PackInfo(
                root=pr,
                name=name,
                description=description,
                body=body,
                files=files,
                has_scripts=bool(sorted_langs),
                script_langs=sorted_langs,
            )
        )
    return packs
