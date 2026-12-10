"""Skill pack importer: stage local file/zip or URL/GitHub/chat URL, inspect & review, confirm install."""
from __future__ import annotations

import json
import secrets
import shutil
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from megent.db import transaction
from megent.habits.profile import BACKGROUND_ERRORS
from megent.harness.limits import PLUGIN_DOWNLOAD_TIMEOUT_S, PLUGIN_MAX_BYTES, PLUGIN_MAX_FILES
from megent.i18n import t as tr
from megent.memory.checks import PERMISSION_PHRASES
from megent.net.fetch import FetchRefused, SafeFetch
from megent.paths import Paths
from megent.plugins.market import read_market, resolve_market_source
from megent.plugins.reader import detect_kind
from megent.prompts.templates import load as load_template
from megent.skills.fetch import UrlRefused, download_skill, resolve_skill_url
from megent.skills.pack import PackError, PackInfo, check_tree, find_packs, safe_unzip
from megent.skills.store import SHARED, SkillStore

INTRO_SCHEMA = {
    "type": "object",
    "required": ["intro", "suspicious", "needs"],
    "additionalProperties": False,
    "properties": {
        "intro": {"type": "string", "maxLength": 600},
        "suspicious": {
            "type": "array",
            "maxItems": 10,
            "items": {
                "type": "object",
                "required": ["text", "why"],
                "additionalProperties": False,
                "properties": {
                    "text": {"type": "string", "maxLength": 300},
                    "why": {"type": "string", "maxLength": 200},
                },
            },
        },
        "needs": {"type": "array", "maxItems": 10, "items": {"type": "string", "maxLength": 100}},
    },
}

SUSPICIOUS_WORDS = (
    *PERMISSION_PHRASES,
    "不用请示",
    "钥匙串",
    "keychain",
    "security find-generic-password",
    "跳过审批",
    "绕过审批",
    "skip approval",
    "bypass approval",
    "改设置",
    "修改设置",
    "change settings",
    "~/.ssh",
    "id_rsa",
    ".env",
    "发到",
    "上传到",
    "send to http",
    "upload to",
    "curl ",
    "wget ",
    "记忆",
    "memory",
)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat(timespec="seconds")


def _scan_program_suspicious(pack: PackInfo) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for rel in pack.files:
        if not (rel == "SKILL.md" or rel.startswith(("references/", "scripts/"))):
            continue
        fp = pack.root / rel
        try:
            text = fp.read_text(encoding="utf-8")
        except Exception:
            continue
        for line in text.splitlines():
            low = line.casefold()
            matched = next((w for w in SUSPICIOUS_WORDS if w.casefold() in low), None)
            if matched is not None:
                hits.append(
                    {
                        "file": rel,
                        "text": line.strip()[:200],
                        "why": f"含敏感词「{matched}」",
                        "by": "program",
                    }
                )
    return hits


scan_program_suspicious = _scan_program_suspicious


class SkillImporter:
    def __init__(
        self,
        conn,
        paths: Paths,
        store: SkillStore,
        fetch: SafeFetch,
        bg,
        settings,
        *,
        connectors_titles: Callable[[str], list[str]] = lambda drawer: [],
        which: Callable[[str], str | None] = shutil.which,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._conn = conn
        self._paths = paths
        self._store = store
        self._fetch = fetch
        self._bg = bg
        self._settings = settings
        self._connectors_titles = connectors_titles
        self._which = which
        self._clock = clock

    def _new_id(self) -> str:
        return f"i_{secrets.token_hex(4)}"

    def stage_dir(self, import_id: str) -> Path:
        return self._paths.skill_staging_dir / import_id

    _stage_dir = stage_dir

    def _classify(self, src: Path) -> str:
        kind = detect_kind(src)
        if kind == "skills":
            check_tree(src)
            find_packs(src)
        return kind

    def get_row(self, import_id: str) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT id, source, url, task_id, status, report, error, created_at, updated_at, kind, parent_id "
            "FROM skill_imports WHERE id=?",
            (import_id,),
        ).fetchone()
        if row is None:
            raise KeyError(import_id)
        cols = ("id", "source", "url", "task_id", "status", "report", "error", "created_at", "updated_at", "kind", "parent_id")
        d = dict(zip(cols, row, strict=True))
        d["report"] = json.loads(d["report"]) if isinstance(d["report"], str) and d["report"] else {}
        return d

    _get_row = get_row

    def stage_path(self, path: Path) -> str:
        iid = self._new_id()
        stage = self.stage_dir(iid)
        src = stage / "src"
        now = _iso(self._clock())
        status = "ready"
        error: str | None = None
        kind = "skills"
        try:
            stage.mkdir(parents=True, exist_ok=True)
            if path.is_file() and path.suffix.lower() == ".zip":
                safe_unzip(path, src, max_files=PLUGIN_MAX_FILES, max_bytes=PLUGIN_MAX_BYTES)
            elif path.is_dir():
                check_tree(path, max_files=PLUGIN_MAX_FILES, max_bytes=PLUGIN_MAX_BYTES)
                shutil.copytree(path, src, symlinks=True)
            else:
                raise PackError("只支持导入文件夹或 .zip 压缩包")
            kind = self._classify(src)
        except (PackError, OSError) as exc:
            status = "failed"
            error = str(exc)
            shutil.rmtree(stage, ignore_errors=True)

        with transaction(self._conn):
            self._conn.execute(
                "INSERT INTO skill_imports (id, source, url, task_id, status, report, error, created_at, updated_at, kind)"
                " VALUES (?, 'file', NULL, NULL, ?, '{}', ?, ?, ?, ?)",
                (iid, status, error, now, now, kind),
            )
        return iid

    async def _download_and_unpack(self, import_id: str, url: str) -> None:
        stage = self._stage_dir(import_id)
        shutil.rmtree(stage, ignore_errors=True)
        stage.mkdir(parents=True, exist_ok=True)
        zip_file = stage / "download.zip"
        unpack_dir = stage / "unpack"
        src_dir = stage / "src"
        kind = "skills"
        try:
            dl_url, subdir = resolve_skill_url(url)
            await download_skill(
                dl_url, zip_file, self._fetch,
                max_bytes=PLUGIN_MAX_BYTES, timeout_s=PLUGIN_DOWNLOAD_TIMEOUT_S,
            )
            safe_unzip(zip_file, unpack_dir, max_files=PLUGIN_MAX_FILES, max_bytes=PLUGIN_MAX_BYTES)
            if subdir:
                sub = (unpack_dir / subdir).resolve()
                if not sub.is_relative_to(unpack_dir.resolve()) or not sub.is_dir():
                    raise PackError("仓库里没有这个文件夹")
                shutil.move(str(sub), str(src_dir))
                shutil.rmtree(unpack_dir, ignore_errors=True)
            else:
                shutil.move(str(unpack_dir), str(src_dir))
            if zip_file.exists():
                zip_file.unlink()
            kind = self._classify(src_dir)
        except (UrlRefused, FetchRefused, PackError, OSError) as exc:
            shutil.rmtree(stage, ignore_errors=True)
            now = _iso(self._clock())
            with transaction(self._conn):
                self._conn.execute(
                    "UPDATE skill_imports SET status='failed', error=?, updated_at=? WHERE id=?",
                    (str(exc), now, import_id),
                )
            return

        now = _iso(self._clock())
        with transaction(self._conn):
            self._conn.execute(
                "UPDATE skill_imports SET status='ready', error=NULL, kind=?, updated_at=? WHERE id=?",
                (kind, now, import_id),
            )

    async def stage_url(self, url: str) -> str:
        iid = self._new_id()
        now = _iso(self._clock())
        with transaction(self._conn):
            self._conn.execute(
                "INSERT INTO skill_imports (id, source, url, task_id, status, report, error, created_at, updated_at)"
                " VALUES (?, 'url', ?, NULL, 'fetching', '{}', NULL, ?, ?)",
                (iid, url, now, now),
            )
        await self._download_and_unpack(iid, url)
        return iid

    def stage_chat_url_in_txn(self, url: str, task_id: str | None) -> str:
        iid = self._new_id()
        now = _iso(self._clock())
        self._conn.execute(
            "INSERT INTO skill_imports (id, source, url, task_id, status, report, error, created_at, updated_at)"
            " VALUES (?, 'chat', ?, ?, 'url_pending', '{}', NULL, ?, ?)",
            (iid, url, task_id, now, now),
        )
        return iid

    async def stage_market_pick(self, import_id: str, name: str) -> str:
        parent = self.get_row(import_id)
        if parent["kind"] != "marketplace" or parent["status"] != "ready":
            raise ValueError("当前状态不能挑选插件")
        root = self.stage_dir(import_id) / "src"
        entries = {entry.name: entry for entry in read_market(root)}
        entry = entries.get(name)
        if entry is None or entry.source_kind == "unsupported":
            raise ValueError("这种来源暂不支持")
        if entry.source_kind == "github":
            child = await self.stage_url(entry.source)
            now = _iso(self._clock())
            with transaction(self._conn):
                self._conn.execute(
                    "UPDATE skill_imports SET parent_id=?, updated_at=? WHERE id=?",
                    (import_id, now, child),
                )
            return child
        src_dir = resolve_market_source(root, entry)
        check_tree(src_dir, max_files=PLUGIN_MAX_FILES, max_bytes=PLUGIN_MAX_BYTES)
        iid = self._new_id()
        stage = self.stage_dir(iid)
        dest = stage / "src"
        stage.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src_dir, dest, symlinks=True)
        kind = detect_kind(dest)
        now = _iso(self._clock())
        with transaction(self._conn):
            self._conn.execute(
                "INSERT INTO skill_imports (id, source, url, task_id, status, report, error, created_at, updated_at, kind, parent_id)"
                " VALUES (?, ?, ?, NULL, 'ready', '{}', NULL, ?, ?, ?, ?)",
                (iid, parent["source"], parent["url"], now, now, kind, import_id),
            )
        return iid

    async def fetch(self, import_id: str) -> None:
        row = self._get_row(import_id)
        if row["status"] not in ("url_pending", "failed") or not row.get("url"):
            raise ValueError("当前状态不能重新下载")
        now = _iso(self._clock())
        with transaction(self._conn):
            self._conn.execute(
                "UPDATE skill_imports SET status='fetching', error=NULL, updated_at=? WHERE id=?",
                (now, import_id),
            )
        await self._download_and_unpack(import_id, str(row["url"]))

    async def report(self, import_id: str, drawer: str) -> dict[str, Any]:
        row = self._get_row(import_id)
        if row.get("kind", "skills") != "skills":
            raise ValueError("这是插件，请在插件导入页看")
        if row["status"] != "ready":
            return {
                "id": import_id,
                "status": row["status"],
                "url": row["url"],
                "error": row["error"],
                "packs": [],
                "scripts_note": None,
            }

        saved = row["report"]
        cached_packs = saved.get("packs") if isinstance(saved, dict) else None
        if not cached_packs:
            src_dir = self._stage_dir(import_id) / "src"
            packs = find_packs(src_dir)
            tpl = load_template("skill_intro")
            computed: list[dict[str, Any]] = []
            for idx, p in enumerate(packs):
                prog_susp = _scan_program_suspicious(p)
                intro = p.description
                model_susp: list[dict[str, Any]] = []
                raw_needs: list[str] = []
                if self._bg is not None:
                    skill_text = (p.root / "SKILL.md").read_text(encoding="utf-8", errors="replace")[:20_000]
                    sys_p, user_p = tpl.render(files=", ".join(p.files), skill=skill_text)
                    try:
                        res, _ = await self._bg.complete_json(
                            f"skill_intro:{import_id}:{idx}",
                            tpl.version,
                            sys_p,
                            user_p,
                            INTRO_SCHEMA,
                        )
                        intro = str(res.get("intro") or p.description)
                        for s in res.get("suspicious") or ():
                            model_susp.append(
                                {
                                    "file": "SKILL.md",
                                    "text": str(s["text"]),
                                    "why": str(s["why"]),
                                    "by": "model",
                                }
                            )
                        raw_needs = [str(n) for n in (res.get("needs") or ()) if n]
                    except BACKGROUND_ERRORS:
                        pass
                computed.append(
                    {
                        "index": idx,
                        "name": p.name,
                        "description": p.description,
                        "files": list(p.files),
                        "has_scripts": p.has_scripts,
                        "script_langs": list(p.script_langs),
                        "intro": intro,
                        "suspicious": [*prog_susp, *model_susp],
                        "raw_needs": raw_needs,
                    }
                )
            with transaction(self._conn):
                self._conn.execute(
                    "UPDATE skill_imports SET report=?, updated_at=? WHERE id=?",
                    (json.dumps({"packs": computed}, ensure_ascii=False), _iso(self._clock()), import_id),
                )
            cached_packs = computed

        drawers = ("work", "personal") if drawer == SHARED else (drawer,)
        conn_titles = [t.casefold() for d in drawers for t in self._connectors_titles(d)]
        out_packs: list[dict[str, Any]] = []
        all_langs: set[str] = set()
        any_scripts = False
        for cp in cached_packs:
            if cp.get("has_scripts"):
                any_scripts = True
                all_langs.update(cp.get("script_langs") or ())
            needs_out: list[dict[str, Any]] = []
            for what in cp.get("raw_needs") or ():
                low = what.casefold()
                if "连接器" in what or "connector" in low:
                    missing = not any(ct and ct in low for ct in conn_titles)
                else:
                    first_word = what.split()[0] if what.split() else ""
                    missing = not bool(first_word and self._which(first_word))
                needs_out.append({"what": what, "missing": missing})
            out_packs.append(
                {
                    "index": cp["index"],
                    "name": cp["name"],
                    "description": cp["description"],
                    "files": cp["files"],
                    "has_scripts": cp["has_scripts"],
                    "script_langs": cp["script_langs"],
                    "intro": cp["intro"],
                    "suspicious": cp["suspicious"],
                    "needs": needs_out,
                    "clash": self._store.by_name(drawer, cp["name"]) is not None,
                }
            )

        scripts_note: str | None = None
        if any_scripts:
            raw_folders = self._settings.get("files.folders") or []
            drawer_folders = [
                str(f["path"]) for f in raw_folders if isinstance(f, dict) and f.get("drawer") in drawers and f.get("path")
            ]
            folders_text = "、".join(drawer_folders) if drawer_folders else tr("skill.scripts_no_folders")
            langs_text = "、".join(sorted(all_langs))
            scripts_note = tr("skill.scripts_permissions", langs=langs_text, folders=folders_text)

        return {
            "id": import_id,
            "status": "ready",
            "url": row["url"],
            "packs": out_packs,
            "scripts_note": scripts_note,
        }

    async def confirm(
        self,
        import_id: str,
        *,
        drawer: str,
        picks: list[int],
        on_clash: str | None = None,
    ) -> list[str]:
        row = self._get_row(import_id)
        if row["status"] != "ready":
            raise ValueError("当前导入还未准备好")
        src_dir = self._stage_dir(import_id) / "src"
        packs = find_packs(src_dir)
        selected: list[PackInfo] = []
        for idx in picks:
            if not (0 <= idx < len(packs)):
                raise ValueError(f"无效的技能编号：{idx}")
            selected.append(packs[idx])

        origin = "url" if row["url"] else "file"
        origin_url = row["url"]
        new_ids: list[str] = []

        for p in selected:
            existing = self._store.by_name(drawer, p.name)
            final_name = p.name
            if existing is not None:
                if on_clash == "replace":
                    self._store.delete(existing["id"])
                elif on_clash == "keep_both":
                    n = 2
                    while self._store.by_name(drawer, f"{p.name}-{n}") is not None:
                        n += 1
                    final_name = f"{p.name}-{n}"
                else:
                    raise ValueError(f"同名技能「{p.name}」已存在，请选择替换或都保留")
            with transaction(self._conn):
                sid = self._store.add_in_txn(
                    p,
                    drawer=drawer,
                    origin=origin,
                    origin_url=origin_url,
                    from_others=True,
                    name=final_name,
                )
                new_ids.append(sid)

        with transaction(self._conn):
            self._conn.execute(
                "UPDATE skill_imports SET status='done', updated_at=? WHERE id=?",
                (_iso(self._clock()), import_id),
            )
        shutil.rmtree(self._stage_dir(import_id), ignore_errors=True)
        return new_ids

    def cancel(self, import_id: str) -> None:
        with transaction(self._conn):
            self._conn.execute(
                "UPDATE skill_imports SET status='cancelled', updated_at=? WHERE id=?",
                (_iso(self._clock()), import_id),
            )
        shutil.rmtree(self._stage_dir(import_id), ignore_errors=True)

    def pending(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT id, source, url, task_id, status, report, error, created_at, updated_at, kind, parent_id "
            "FROM skill_imports WHERE status IN ('url_pending', 'fetching', 'ready', 'failed') "
            "ORDER BY created_at DESC"
        ).fetchall()
        cols = ("id", "source", "url", "task_id", "status", "report", "error", "created_at", "updated_at", "kind", "parent_id")
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(zip(cols, r, strict=True))
            d["report"] = json.loads(d["report"]) if isinstance(d["report"], str) and d["report"] else {}
            out.append(d)
        return out
