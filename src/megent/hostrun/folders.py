"""Validation, macOS privacy probing, and task prompt descriptions for the user's local folders."""

from __future__ import annotations

import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from megent.drawers import TASK_DRAWERS, Drawer
from megent.harness import limits
from megent.hostrun.profile import PRIVATE, expand
from megent.i18n import t
from megent.paths import Paths

if TYPE_CHECKING:
    from megent.settings import Settings


@dataclass(frozen=True)
class Folder:
    """Validated user folder setting configured for one drawer."""

    path: Path
    drawer: str
    access: str


def python_path() -> str:
    """Return resolved path to the current Python executable for FDA prompts."""
    return str(Path(sys.executable).resolve())


def load(settings: Settings, *, user_home: Path | None = None) -> list[Folder]:
    """Load configured local folders with resolved paths."""
    home_dir = user_home if user_home is not None else Path.home()
    out: list[Folder] = []
    for item in settings.get("files.folders") or ():
        raw_path = str(item.get("path") or "")
        if not raw_path:
            continue
        drawer = Drawer.parse(str(item.get("drawer") or "")).value
        access = str(item.get("access") or "read")
        out.append(Folder(path=expand(raw_path, home_dir), drawer=drawer, access=access))
    return out


def for_drawer(settings: Settings, drawer: str, *, user_home: Path | None = None) -> list[Folder]:
    """Return configured local folders belonging to drawer."""
    parsed = Drawer.parse(drawer)
    if parsed not in TASK_DRAWERS:
        return []
    return [f for f in load(settings, user_home=user_home) if f.drawer == parsed.value]


def readable(path: Path) -> str | None:
    """Probe whether Python can list directory entries on path."""
    try:
        os.listdir(path)
        return None
    except PermissionError:
        return "denied"
    except FileNotFoundError:
        return "missing"
    except NotADirectoryError:
        return "not_dir"
    except OSError:
        return "denied"


def _overlaps(a: Path, b: Path) -> bool:
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


def validate(items: list[dict], paths: Paths, user_home: Path) -> list[dict]:
    """Validate local folder configurations, returning i18n problem descriptors."""
    problems: list[dict] = []
    if len(items) > limits.FOLDERS_MAX:
        problems.append({"key": "folders.err.too_many", "params": {}})

    home_r = Path(user_home).resolve(strict=False)
    forbidden = [
        paths.home.resolve(strict=False),
        paths.connectors_dir.resolve(strict=False),
        (home_r / "Library").resolve(strict=False),
        *(expand(priv, home_r) for priv in PRIVATE),
    ]

    valid: list[tuple[Path, str]] = []
    for item in items:
        raw_path = str(item.get("path") or "")
        drawer = Drawer.parse(str(item.get("drawer") or "")).value
        resolved = expand(raw_path, home_r)

        if not resolved.exists() or not resolved.is_dir():
            problems.append({"key": "folders.err.not_dir", "params": {"path": raw_path}})
            continue
        if resolved == Path("/") or resolved == home_r:
            problems.append({"key": "folders.err.too_broad", "params": {"path": raw_path}})
            continue
        if any(_overlaps(resolved, f) for f in forbidden):
            problems.append({"key": "folders.err.forbidden", "params": {"path": raw_path}})
            continue
        valid.append((resolved, drawer))

    seen_pairs: set[tuple[str, str]] = set()
    for i, (pa, da) in enumerate(valid):
        for pb, db in valid[i + 1 :]:
            if da != db and _overlaps(pa, pb):
                pair = (str(pa), str(pb))
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    problems.append({"key": "folders.err.nested_drawers", "params": {"a": str(pa), "b": str(pb)}})

    return problems


IMPORT_FOLDERS_MAX = 20


def _maybe_dir(path: Path) -> bool:
    """是文件夹，或者 macOS 不让看（没给完全磁盘访问权限时连 stat 都可能被拒）：先收下，盘点时再提示权限。"""
    try:
        return stat.S_ISDIR(os.stat(path).st_mode)
    except PermissionError:
        return True
    except OSError:
        return False


def validate_import(raw_paths: list[str], paths: Paths, user_home: Path) -> tuple[list[str], list[dict]]:
    """导入页"要读的文件夹"：返回 (规整后的绝对路径, 问题)。规则和本机文件夹一样：不能是根目录、整个用户目录，
    不能碰 MEgent 自己的数据、~/Library 和 ~/.ssh 这类地方；彼此不能一个套一个（同一份文件会读两遍）。"""
    problems: list[dict] = []
    if len(raw_paths) > IMPORT_FOLDERS_MAX:
        problems.append({"key": "import.folders_err.too_many", "params": {"max": IMPORT_FOLDERS_MAX}})
    home_r = Path(user_home).resolve(strict=False)
    forbidden = [
        paths.home.resolve(strict=False),
        paths.connectors_dir.resolve(strict=False),
        (home_r / "Library").resolve(strict=False),
        *(expand(priv, home_r) for priv in PRIVATE),
    ]
    valid: list[Path] = []
    for raw in raw_paths:
        resolved = expand(raw, home_r)
        if not _maybe_dir(resolved):
            problems.append({"key": "folders.err.not_dir", "params": {"path": raw}})
        elif resolved == Path("/") or resolved == home_r:
            problems.append({"key": "folders.err.too_broad", "params": {"path": raw}})
        elif any(_overlaps(resolved, f) for f in forbidden):
            problems.append({"key": "folders.err.forbidden", "params": {"path": raw}})
        elif any(_overlaps(resolved, v) for v in valid):
            other = next(v for v in valid if _overlaps(resolved, v))
            problems.append({"key": "import.folders_err.nested", "params": {"a": str(other), "b": str(resolved)}})
        else:
            valid.append(resolved)
    return [str(v) for v in valid], problems


def describe_for_task(settings: Settings, drawer: str, *, user_home: Path | None = None) -> str | None:
    """Format the per-drawer folder notice for a task prompt, or None if none configured."""
    folders = for_drawer(settings, drawer, user_home=user_home)
    if not folders:
        return None
    lines = [f"- {f.path}（{t(f'folders.access.{f.access}')}）" for f in folders]
    return t("task.folders_note", lines="\n".join(lines))


def health_problems(settings: Settings, *, user_home: Path | None = None) -> list[dict]:
    """Return health.folder_unreadable problem dicts for any configured folder blocked by macOS TCC."""
    home_dir = user_home if user_home is not None else Path.home()
    py = python_path()
    out: list[dict] = []
    for item in settings.get("files.folders") or ():
        raw_path = str(item.get("path") or "")
        if not raw_path:
            continue
        p = expand(raw_path, home_dir)
        if readable(p) == "denied":
            out.append({"text_key": "health.folder_unreadable", "params": {"path": str(p), "python": py}})
    return out
