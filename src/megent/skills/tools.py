"""Agent service tools for skills: SkillRead, SkillCopy (with O_NOFOLLOW writes), SkillFind, and startup catalog."""
from __future__ import annotations

import os
import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agentscope.message import ToolResultState

from megent.db import transaction
from megent.harness.limits import (
    SKILL_CATALOG_CHARS,
    SKILL_CATALOG_MAX,
    SKILL_READ_MAX_CHARS,
)
from megent.hostrun.nofollow import nofollow_rmtree, nofollow_write
from megent.outbox import OutgoingKind
from megent.paths import Paths
from megent.prompts import builtin
from megent.skills.fingerprint import skill_tree_sha256
from megent.skills.pack import SCRIPT_LANGS, _is_junk_rel
from megent.skills.presets import ORIGIN as PRESET_ORIGIN
from megent.skills.store import SkillStore
from megent.tools.service_tools import ServiceTools, ToolOutcome


def _list_pack_files(root: Path) -> list[str]:
    files: list[str] = []

    def _walk(cur: Path, rel_prefix: str) -> None:
        with os.scandir(cur) as it:
            entries = sorted(it, key=lambda e: e.name)
        for entry in entries:
            rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
            if _is_junk_rel(rel):
                continue
            if entry.is_dir(follow_symlinks=False):
                _walk(Path(entry.path), rel)
            elif entry.is_file(follow_symlinks=False):
                files.append(rel)

    _walk(root, "")
    files.sort()
    return files


class SkillTools:
    def __init__(
        self,
        conn,
        paths: Paths,
        store: SkillStore,
        tasks,
        notifier,
        clock=time.time,
    ) -> None:
        self._conn = conn
        self._paths = paths
        self._store = store
        self._tasks = tasks
        self._notifier = notifier
        self._clock = clock
        self.doctools_ready: Callable[[], bool] | None = None

    def register(self, service_tools: ServiceTools) -> None:
        service_tools.register("SkillRead", self.read)
        service_tools.register("SkillCopy", self.copy)
        service_tools.register("SkillFind", self.find)

    async def _open(
        self,
        drawer: str,
        name: str,
        rel: str | None,
        prompt_version: str | None,
    ) -> tuple[dict[str, Any] | None, Path | None, ToolOutcome | None]:
        skill = self._store.for_task(drawer, name)
        if skill is None:
            return None, None, ToolOutcome(f"没有这个技能包：{name}。可以用 SkillFind 找。", ToolResultState.ERROR)
        if not skill.get("enabled", 1):
            if skill.get("disabled_reason") == "tampered":
                msg = builtin.NOTE_SKILL_TAMPERED.format(name=name)
            else:
                msg = builtin.NOTE_SKILL_OFF.format(name=name)
            return None, None, ToolOutcome(msg, ToolResultState.ERROR)

        skill_dir = self._store.dir_of(skill["id"])
        actual_sha = skill_tree_sha256(skill_dir)
        if actual_sha != skill["tree_sha256"]:
            oid: int | None = None
            with transaction(self._conn):
                self._store.set_enabled_in_txn(skill["id"], False, "tampered")
                if self._notifier is not None:
                    oid = self._notifier.enqueue(
                        None,
                        OutgoingKind.TEXT,
                        {"text_key": "skill.tampered", "params": {"name": name}},
                        purpose="notice",
                        hold=False,
                    )
            if oid is not None and self._notifier is not None:
                await self._notifier.announce(oid)
            msg = builtin.NOTE_SKILL_TAMPERED.format(name=name)
            return None, None, ToolOutcome(msg, ToolResultState.ERROR)

        if rel is None:
            return skill, skill_dir, None

        if not rel or "\\" in rel or rel.startswith("/"):
            return None, None, ToolOutcome(f"无效的文件路径：{rel}", ToolResultState.ERROR)
        parts = [p for p in rel.split("/") if p]
        if not parts or any(p in (".", "..") for p in parts):
            return None, None, ToolOutcome(f"无效的文件路径：{rel}", ToolResultState.ERROR)

        cur = skill_dir
        for seg in parts:
            cand = cur / seg
            try:
                st = os.lstat(cand)
            except FileNotFoundError:
                return None, None, ToolOutcome(f"技能包 {name} 里没有 {rel}。", ToolResultState.ERROR)
            if stat.S_ISLNK(st.st_mode):
                return None, None, ToolOutcome(f"技能包路径不能是链接：{rel}", ToolResultState.ERROR)
            cur = cand

        resolved = cur.resolve()
        root_resolved = skill_dir.resolve()
        if resolved != root_resolved and not resolved.is_relative_to(root_resolved):
            return None, None, ToolOutcome(f"无效的文件路径：{rel}", ToolResultState.ERROR)

        return skill, cur, None

    async def read(self, lease, cfg, args: dict[str, Any], record_id: int | None) -> ToolOutcome:
        drawer_val = cfg.drawer.value if hasattr(cfg.drawer, "value") else str(cfg.drawer)
        name = str(args["name"])
        rel = args.get("file")
        skill, target, err = await self._open(drawer_val, name, rel, cfg.prompt_version)
        if err is not None:
            return err
        assert skill is not None and target is not None

        preset = skill.get("origin") == PRESET_ORIGIN
        label = (builtin.LABEL_SKILL_PRESET if preset else builtin.LABEL_SKILL_MATERIAL).format(name=name)
        if rel is None:
            skill_md = target / "SKILL.md"
            raw_text = skill_md.read_text(encoding="utf-8", errors="replace")
            files = _list_pack_files(target)
            file_lines = "\n".join(f"- {f}" for f in files)
            body = f"{raw_text.rstrip()}\n\n文件清单：\n{file_lines}"
        else:
            if target.is_dir():
                return ToolOutcome(f"{rel} 是文件夹，请指定具体文件或用 SkillCopy。", ToolResultState.ERROR)
            raw_bytes = target.read_bytes()
            if b"\x00" in raw_bytes:
                return ToolOutcome("这是一个二进制文件，用 SkillCopy 拿到工作目录里用。")
            try:
                body = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                return ToolOutcome("这是一个二进制文件，用 SkillCopy 拿到工作目录里用。")

        full = f"{label}\n{body}"
        if len(full) > SKILL_READ_MAX_CHARS:
            suffix = "\n…（太长，已截断）"
            full = full[: SKILL_READ_MAX_CHARS - len(suffix)] + suffix

        def _commit() -> list[int]:
            self._store.record_use_in_txn(lease.task_id, skill, "SkillRead")
            return []

        return ToolOutcome(full, commit=_commit)

    async def copy(self, lease, cfg, args: dict[str, Any], record_id: int | None) -> ToolOutcome:
        drawer_val = cfg.drawer.value if hasattr(cfg.drawer, "value") else str(cfg.drawer)
        name = str(args["name"])
        rel = str(args["path"]).strip("/")
        skill, target, err = await self._open(drawer_val, name, rel, cfg.prompt_version)
        if err is not None:
            return err
        assert skill is not None and target is not None

        skill_dir = self._store.dir_of(skill["id"])
        to_copy: list[tuple[str, Path]] = []
        if target.is_file():
            rel_in_pack = target.relative_to(skill_dir).as_posix()
            to_copy.append((rel_in_pack, target))
        else:
            for rfile in _list_pack_files(target):
                src_fp = target / rfile
                rel_in_pack = src_fp.relative_to(skill_dir).as_posix()
                to_copy.append((rel_in_pack, src_fp))

        work = self._paths.task_dirs(lease.task_id).work
        dest_rel_root = f"skills/{name}/{rel}"
        try:
            nofollow_rmtree(work, dest_rel_root)
            for rel_in_pack, src_fp in to_copy:
                data = src_fp.read_bytes()
                is_script = rel_in_pack.startswith("scripts/") or src_fp.suffix.lower() in SCRIPT_LANGS
                mode = 0o755 if is_script else 0o644
                nofollow_write(work, f"skills/{name}/{rel_in_pack}", data, file_mode=mode)
        except PermissionError:
            try:
                nofollow_rmtree(work, dest_rel_root)
            except Exception:
                pass
            return ToolOutcome(
                f"工作目录里 skills/{name} 这条路径上有链接，不复制。",
                ToolResultState.ERROR,
            )

        def _commit() -> list[int]:
            self._store.record_use_in_txn(lease.task_id, skill, "SkillCopy")
            return []

        def _discard() -> None:
            try:
                nofollow_rmtree(work, dest_rel_root)
            except Exception:
                pass

        return ToolOutcome(
            f"已复制到工作目录：{dest_rel_root}（{len(to_copy)} 个文件）。",
            commit=_commit,
            discard=_discard,
        )

    async def find(self, lease, cfg, args: dict[str, Any], record_id: int | None) -> ToolOutcome:
        drawer_val = cfg.drawer.value if hasattr(cfg.drawer, "value") else str(cfg.drawer)
        query = str(args.get("query") or "")
        page = int(args.get("page") or 1)
        items, total = self._store.find(drawer_val, query, page)
        if not items:
            return ToolOutcome("这个抽屉里没有符合的技能包。")
        lines = [f"- {it['name']}：{str(it['description'])[:200]}" for it in items]
        lines.append(f"共 {total} 个，第 {page} 页。")
        return ToolOutcome("\n".join(lines))

    def catalog_text(self, drawer: str, prompt_version: str | None) -> str:
        enabled = self._store.enabled(drawer)
        if not enabled:
            return ""
        # Presets first, so the cap on how many are listed never pushes them out.
        enabled.sort(key=lambda s: s["origin"] != PRESET_ORIGIN)
        head = builtin.HEAD_SKILLS
        lines: list[str] = []
        used_chars = 0
        for s in enabled:
            if len(lines) >= SKILL_CATALOG_MAX:
                break
            line = f"- {s['name']}：{str(s['description'])[:200]}"
            if lines and used_chars + len(line) + 1 > SKILL_CATALOG_CHARS:
                break
            lines.append(line)
            used_chars += len(line) + 1
        rem = len(enabled) - len(lines)
        out = head + "\n" + "\n".join(lines)
        if any(item.get("plugin_id") for item in enabled[:len(lines)]):
            out += "\n" + builtin.NOTE_SKILLS_PLUGIN
        if rem > 0:
            more = builtin.NOTE_SKILLS_MORE.format(n=rem)
            out += "\n" + more
        presets = [s["name"] for s in enabled[:len(lines)] if s["origin"] == PRESET_ORIGIN]
        if presets:
            out += "\n" + builtin.NOTE_SKILLS_PRESET.format(names="、".join(presets))
            if self.doctools_ready is not None and not self.doctools_ready():
                out += "\n" + builtin.NOTE_DOCTOOLS_PENDING
        return out
