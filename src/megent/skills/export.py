"""Explicit, source-bound skill export drafts. Models have no tools here."""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import shlex
import time
import tempfile
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from megent.aio import spawn
from megent.db import transaction
from megent.habits.profile import forget_epoch, original_request
from megent.harness.limits import (
    SKILL_BODY_MAX_CHARS, SKILL_DRAFT_KEEP_S, SKILL_NOTES_MAX, SKILL_PREFS_MAX, SKILL_SIMILAR_MAX,
)
from megent.outbox import OutgoingKind
from megent.prompts.templates import load
from megent.skills.hint import chain_root, same_kind_done, used_foreign_skill
from megent.skills.pack import SCRIPT_LANGS
from megent.skills.scrub import Scrubber, known_names

PRIVACY_SCHEMA = {"type": "object", "required": ["suspicious"], "additionalProperties": False,
    "properties": {"suspicious": {"type": "array", "maxItems": 30, "items": {
        "type": "object", "required": ["file", "text", "why"], "additionalProperties": False,
        "properties": {"file": {"type": "string", "maxLength": 200}, "text": {"type": "string", "maxLength": 300},
                       "why": {"type": "string", "maxLength": 200}}}}}}

EXPORT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["name", "description", "when", "steps", "style", "pitfalls", "checks"],
    "properties": {
        "name": {"type": "string", "pattern": "^[a-z0-9]+(?:-[a-z0-9]+)*$", "maxLength": 64},
        "description": {"type": "string", "minLength": 1, "maxLength": 600},
        "when": {"type": "string", "maxLength": 1000},
        **{k: {"type": "array", "maxItems": 30, "items": {"type": "string", "maxLength": 500},
                **({"minItems": 1} if k == "steps" else {})} for k in ("steps", "style", "pitfalls", "checks")},
        "references": {"type": "array", "maxItems": 5, "items": {
            "type": "object", "additionalProperties": False, "required": ["path", "text"],
            "properties": {"path": {"type": "string", "pattern": r"^references/[a-z0-9_-]{1,40}\.md$"},
                           "text": {"type": "string", "maxLength": 20000}}}},
    },
}


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat()


class ExportRefused(Exception):
    def __init__(self, key: str, **params) -> None:
        self.key, self.params = key, params
        super().__init__(key)


@dataclass(frozen=True)
class Source:
    kind: str
    ref: str
    version: int | None = None


@dataclass
class Materials:
    drawer: str
    root: str
    chain: list[str]
    chain_text: str
    similar_text: str
    notes_text: str
    habits_text: str
    prefs_text: str
    scripts: list[tuple[str, str]]
    sources: list[Source]
    from_others: bool


FileText = Callable[[Path], Awaitable[str | None]]


def file_text_from(parse_one) -> FileText:
    async def read(path: Path) -> str | None:
        from megent.distill.parse import Parsed
        result = await parse_one(path)
        if not isinstance(result, Parsed):
            return None
        return "\n".join(str(segment.text) for segment in result.segments)[:20000]
    return read


class SkillExporter:
    def __init__(self, conn, paths, history, tasks, plans, notes, recall, habits, bg, notifier, *,
                 file_text: FileText, settings, redactor, store=None, autostart=True, clock=time.time):
        self._conn, self._paths, self._history, self._tasks = conn, paths, history, tasks
        self._plans, self._notes, self._recall, self._habits = plans, notes, recall, habits
        self._bg, self._notifier = bg, notifier
        self._file_text, self._settings, self._redactor = file_text, settings, redactor
        self._store, self._autostart, self._clock = store, autostart, clock
        self._locks: dict[str, asyncio.Lock] = {}
        from megent.skills.forget import SkillDraftGuard
        self.guard = SkillDraftGuard(conn, paths)
        if notifier is not None:
            self.guard.bind_notifier(notifier)

    def check_start(self, task_id: str) -> tuple[str, list[str], str]:
        if isinstance(task_id, str) and task_id.startswith("cm_"):
            raise ExportRefused("skill.export_copyme")
        row = self._conn.execute("SELECT drawer FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None or row[0] not in ("work", "personal"):
            raise ExportRefused("skill.export_not_done")
        root, drawer = chain_root(self._conn, task_id), row[0]
        rows = self._conn.execute(
            "WITH RECURSIVE chain(id,depth) AS (SELECT ?,0 UNION "
            "SELECT t.id,c.depth+1 FROM tasks t JOIN chain c ON t.follows_task=c.id WHERE t.drawer=?) "
            "SELECT t.id,t.state FROM chain c JOIN tasks t ON t.id=c.id ORDER BY c.depth,t.created_at,t.rowid",
            (root, drawer),
        ).fetchall()
        if not rows or rows[-1][1] != "done":
            raise ExportRefused("skill.export_not_done")
        return root, [r[0] for r in rows], drawer

    async def _notice(self, tid: str | None, key: str, **params) -> None:
        if self._notifier is None:
            return
        with transaction(self._conn):
            oid = self._notifier.enqueue(tid, OutgoingKind.TEXT, {"text_key": key, "params": params}, purpose="notice")
        await self._notifier.announce(oid)

    def start_in_txn(self, task_id: str):
        root, chain, drawer = self.check_start(task_id)
        did, now = "d_" + secrets.token_hex(4), float(self._clock())
        self._conn.execute(
            "INSERT INTO skill_drafts(id,root_task,task_id,drawer,status,created_at,updated_at,expires_at) "
            "VALUES (?,?,?,?,'making',?,?,?)", (did, root, chain[-1], drawer, _iso(now), _iso(now), _iso(now + SKILL_DRAFT_KEEP_S)),
        )
        oid = self._notifier.enqueue(chain[-1], OutgoingKind.TEXT,
            {"text_key": "skill.export_started", "params": {"title": self._tasks.get(root).title}}, purpose="notice") if self._notifier else None
        return did, oid

    def launch(self, draft_id):
        if self._autostart:
            spawn(self.make(draft_id), what=f"skill_export:{draft_id}")

    async def start(self, task_id: str) -> str:
        with transaction(self._conn):
            did, oid = self.start_in_txn(task_id)
        self.launch(did)
        if oid is not None:
            await self._notifier.announce(oid)
        return did

    def _source_file(self, ref: str) -> Path | None:
        return self.guard._file(ref)

    def source_valid(self, source: Source) -> bool:
        c, ref = self._conn, source.ref
        if source.kind == "task":
            return c.execute("SELECT 1 FROM tasks WHERE id=?", (ref,)).fetchone() is not None
        if source.kind == "entry":
            return c.execute("SELECT 1 FROM entries WHERE id=? AND deleted=0", (ref,)).fetchone() is not None
        if source.kind in ("habit", "record", "note"):
            table = "work_notes" if source.kind == "note" else "memory_records"
            return c.execute(f"SELECT 1 FROM {table} WHERE id=? AND status='active' AND version=?",
                             (ref, source.version)).fetchone() is not None
        if source.kind == "habit_obs":
            return c.execute("SELECT 1 FROM habit_observations WHERE id=?", (ref,)).fetchone() is not None
        if source.kind == "file":
            path = self._source_file(ref)
            return path is not None and (source.version is None or path.stat().st_mtime_ns == source.version)
        return False

    async def gather(self, root: str, chain: list[str], drawer: str) -> Materials:
        sources: dict[tuple[str, str], Source] = {}
        scripts: dict[str, str] = {}

        def remember(kind, ref, version=None):
            sources[(kind, str(ref))] = Source(kind, str(ref), version)

        async def files(tid: str) -> list[str]:
            result = []
            base = self._paths.delivered_root / tid
            if base.is_dir() and not base.is_symlink():
                for path in sorted(base.rglob("*")):
                    ref = f"delivered:{tid}/{path.relative_to(base).as_posix()}"
                    checked = self._source_file(ref)
                    if checked is not None:
                        version = checked.stat().st_mtime_ns
                        text = await self._file_text(checked)
                        if text:
                            remember("file", ref, version)
                            result.append(f"交付的文件《{path.name}》：\n{text[:20000]}")
            for sha, name in self._conn.execute("SELECT sha256,orig_name FROM file_returns WHERE followed_task=? AND status='done'", (tid,)).fetchall():
                ref = "returned:" + sha
                checked = self._source_file(ref)
                if checked is not None:
                    version = checked.stat().st_mtime_ns
                    text = await self._file_text(checked)
                    if text:
                        remember("file", ref, version)
                        result.append(f"用户发回的文件《{name}》：\n{text[:20000]}")
            return result

        def words(tid: str) -> list[str]:
            session = self._tasks.get(tid).session_id
            out = []
            for eid, content in self._conn.execute(
                "SELECT id,content FROM entries WHERE session_id=? AND kind='user_message' AND role='user' AND deleted=0 ORDER BY id", (session,),
            ):
                remember("entry", eid)
                out.append("用户说：" + str(json.loads(content).get("text", "")))
            return out

        parts = []
        for i, tid in enumerate(chain, 1):
            task = self._tasks.get(tid)
            remember("task", tid)
            req = original_request(self._history, task.session_id)
            if req:
                remember("entry", req.id)
            plan = self._plans.get(tid)
            parts.append(f"## 任务 {i}：{task.title}\n原话：{req.content.get('text', '') if req else ''}\n"
                         f"计划：{json.dumps(plan.steps if plan else [], ensure_ascii=False)}\n交付：{self._tasks.final_text(tid) or ''}\n"
                         + "\n".join([*await files(tid), *words(tid)]))
            written: set[str] = set()
            executed = []
            for call_id, tool, changed, exit_code in self._conn.execute(
                "SELECT call_id,tool,files_changed,exit_code FROM tool_calls WHERE task_id=? AND outcome='ok'", (tid,),
            ):
                written.update(json.loads(changed or "[]"))
                if tool == "Bash" and exit_code == 0:
                    row = self._conn.execute("SELECT id,content FROM entries WHERE session_id=? AND as_block_id=? AND kind='model_tool_call' AND deleted=0", (task.session_id, call_id)).fetchone()
                    if row:
                        args = json.loads(row[1]).get("input", {})
                        if isinstance(args, str):
                            try:
                                args = json.loads(args)
                            except ValueError:
                                continue
                        if isinstance(args, dict) and isinstance(args.get("command"), str):
                            executed.append((row[0], args["command"]))
            for rel in sorted(written):
                path = self._paths.task_dirs(tid).work / rel
                runs = [(eid, text) for eid, text in executed if self._script_ran(text, rel, path)]
                if path.suffix.lower() not in SCRIPT_LANGS or not runs:
                    continue
                ref = f"script:{tid}/{rel}"
                checked = self._source_file(ref)
                if checked is None or checked.stat().st_size > 200_000:
                    continue
                try:
                    text = checked.read_text(encoding="utf-8")
                except (OSError, UnicodeError):
                    continue
                pack_path = "scripts/" + path.name
                if pack_path in scripts and scripts[pack_path] != text:
                    continue
                scripts[pack_path] = text
                remember("file", ref, checked.stat().st_mtime_ns)
                for eid, _ in runs:
                    remember("entry", eid)
        similar = []
        for tid in [t for t in same_kind_done(self._conn, root) if t not in chain][:SKILL_SIMILAR_MAX]:
            remember("task", tid)
            similar.append("\n".join([*await files(tid), *words(tid)]))
        root_task = self._tasks.get(root)
        persona_id = root_task.persona_id
        req = original_request(self._history, root_task.session_id)
        query = str(req.content.get("text", "")) if req else ""
        try:
            notes = self._notes.search_readonly(drawer, [query, root_task.title], SKILL_NOTES_MAX, persona=persona_id)
        except TypeError:
            notes = self._notes.search_readonly(drawer, [query, root_task.title], SKILL_NOTES_MAX)
        for n in notes:
            remember("note", n.id, n.version)
        try:
            habits = self._habits.matching(chain[-1], drawer, persona=persona_id)
        except TypeError:
            habits = self._habits.matching(chain[-1], drawer)
        for h in habits:
            remember("habit", h.id, h.version)
        observations = self._conn.execute("SELECT id,observed FROM habit_observations WHERE occasion=? AND drawer=?", (root, drawer)).fetchall()
        for oid, _ in observations:
            remember("habit_obs", oid)
        try:
            mem_hits = self._recall.memory_hits(drawer, [query], limit=SKILL_PREFS_MAX, exclude_habits=True, persona=persona_id)
        except TypeError:
            mem_hits = self._recall.memory_hits(drawer, [query], limit=SKILL_PREFS_MAX, exclude_habits=True)
        prefs = [p for p in mem_hits if str(p.type) == "preference"]
        for p in prefs:
            remember("record", p.id, p.version)
        return Materials(drawer, root, chain, "\n\n".join(parts), "\n\n".join(similar),
                         "\n".join(f"{n.topic}: {n.content}" for n in notes),
                         "\n".join([*(h.content for h in habits), *(text for _, text in observations)]),
                         "\n".join(p.content for p in prefs), list(scripts.items()), list(sources.values()),
                         any(used_foreign_skill(self._conn, t) for t in chain))

    @staticmethod
    def _script_ran(command: str, rel: str, path: Path) -> bool:
        """Conservative evidence: an executable invocation, never a mere mention."""
        try:
            tokens = shlex.split(command)
        except ValueError:
            return False
        if not tokens or any(t in {";", "&&", "||", "|"} for t in tokens):
            return False
        candidates = {rel, "./" + rel, str(path)}
        if tokens[0] in candidates:
            return True
        exe = Path(tokens[0]).name
        if exe not in {"python", "python3", "node", "bash", "sh", "zsh", "ruby", "perl", "Rscript"}:
            return False
        args = tokens[1:]
        while args and args[0] in {"-u", "-B", "-I", "-e", "--no-warnings"}:
            # -e is a program string for several runtimes, never a script path.
            if args[0] == "-e":
                return False
            args = args[1:]
        return bool(args and args[0] in candidates)

    def _assemble(self, output: dict) -> dict[str, str]:
        name = output["name"]
        files = {r["path"]: r["text"] for r in output.get("references", [])}
        sections = [("when", "什么时候用"), ("steps", "步骤"), ("style", "风格"), ("pitfalls", "坑"), ("checks", "交付前自查")]
        blocks = {}
        for key, title in sections:
            value = output[key]
            body = value if isinstance(value, str) else "\n".join(f"{i}. {s}" if key == "steps" else f"- {s}" for i, s in enumerate(value, 1))
            blocks[key] = f"## {title}\n{body}"
        moved = set()
        while len(f"# {name}\n\n" + "\n\n".join(blocks.values())) > SKILL_BODY_MAX_CHARS:
            candidates = [k for k in blocks if k != "when" and k not in moved]
            if not candidates:
                raise ValueError("skill body cannot fit")
            key = max(candidates, key=lambda k: len(blocks[k]))
            path = f"references/{key}.md"
            n = 1
            while path in files:
                path = f"references/export-{key}-{n}.md"
                n += 1
            files[path] = blocks[key]
            blocks[key] = f"## {dict(sections)[key]}\n见 {path}"
            moved.add(key)
        header = yaml.safe_dump({"name": name, "description": output["description"], "metadata": {"made_with": "MEgent", "version": 1}},
                                allow_unicode=True, sort_keys=False).strip()
        files["SKILL.md"] = "---\n" + header + "\n---\n# " + name + "\n\n" + "\n\n".join(blocks.values()) + "\n"
        return files

    async def make(self, draft_id: str) -> None:
        lock = self._locks.setdefault(draft_id, asyncio.Lock())
        async with lock:
            row = self._conn.execute("SELECT root_task,status FROM skill_drafts WHERE id=?", (draft_id,)).fetchone()
            if row is None or row[1] != "making":
                return
            try:
                for attempt in range(2):
                    epoch = forget_epoch(self._conn)
                    root, chain, drawer = self.check_start(row[0])
                    materials = await self.gather(root, chain, drawer)
                    template = load("skill_export")
                    system, user = template.render(chain=materials.chain_text, similar=materials.similar_text,
                                                   notes=materials.notes_text, habits=materials.habits_text, prefs=materials.prefs_text)
                    output, _ = await self._bg.complete_json(f"skill_export:{draft_id}", template.version, system, user, EXPORT_SCHEMA)
                    if epoch != forget_epoch(self._conn) or not all(self.source_valid(s) for s in materials.sources):
                        if attempt == 0:
                            continue
                        raise ValueError("sources changed during export")
                    files = self._assemble(output)
                    files.update(materials.scripts)
                    files, replacements, flagged, removed = await self._review_files(draft_id, files, drawer)
                    # Privacy model calls are awaits as well: recheck before any publication.
                    if epoch != forget_epoch(self._conn) or not all(self.source_valid(s) for s in materials.sources):
                        if attempt == 0:
                            continue
                        raise ValueError("sources changed during export")
                    current = self._conn.execute("SELECT status FROM skill_drafts WHERE id=?", (draft_id,)).fetchone()
                    if current is None or current[0] != "making":
                        return
                    self._write_files(draft_id, output["name"], files)
                    with transaction(self._conn):
                        self._conn.execute("DELETE FROM skill_draft_sources WHERE draft_id=?", (draft_id,))
                        self._conn.executemany("INSERT INTO skill_draft_sources(draft_id,kind,ref,version) VALUES (?,?,?,?)",
                                               [(draft_id, s.kind, s.ref, s.version) for s in materials.sources])
                        self._conn.execute("UPDATE skill_drafts SET name=?,from_others=?,status='ready',replacements=?,flagged=?,removed=?,updated_at=? WHERE id=?",
                                           (output["name"], int(materials.from_others), json.dumps(replacements, ensure_ascii=False),
                                            json.dumps(flagged, ensure_ascii=False), json.dumps(removed, ensure_ascii=False), _iso(self._clock()), draft_id))
                    await self._notice(chain[-1], "skill.export_ready", name=output["name"])
                    return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                shutil.rmtree(self._paths.skill_drafts_dir / draft_id, ignore_errors=True)
                self._conn.execute("UPDATE skill_drafts SET status='failed',error=?,updated_at=? WHERE id=?", (type(exc).__name__, _iso(self._clock()), draft_id))
                await self._notice(None, "skill.export_failed", why=type(exc).__name__)

    async def _review_files(self, draft_id, files, drawer):
        from megent.habits.profile import BACKGROUND_ERRORS
        scrubber = self._scrubber(drawer)
        replacements, removed, cleaned = [], [], {}
        for path, text in files.items():
            result = scrubber.scrub(path, text)
            cleaned[path] = result.text
            replacements.extend(asdict(r) for r in result.replacements)
            removed.extend({"file": path, "text": t} for t in result.removed)
        template = load("skill_privacy")
        system, user = template.render(files="\n\n".join(f"=== {p} ===\n{t}" for p, t in cleaned.items()))
        try:
            result, _ = await self._bg.complete_json(f"skill_privacy:{draft_id}", template.version, system, user, PRIVACY_SCHEMA)
            flagged, error = result["suspicious"], None
        except BACKGROUND_ERRORS:
            flagged, error = [], "复查没做成，请自己多看一眼"
        self._conn.execute("UPDATE skill_drafts SET error=? WHERE id=?", (error, draft_id))
        return cleaned, replacements, flagged, removed

    def _scrubber(self, drawer):
        return Scrubber(self._redactor, known_names(self._conn, self._settings, drawer))

    def _live(self, draft_id):
        row = self._conn.execute("SELECT * FROM skill_drafts WHERE id=?", (draft_id,)).fetchone()
        if row is None:
            raise KeyError("草稿不存在")
        if self.guard is not None and self.guard.stale(draft_id):
            with transaction(self._conn):
                self.guard.drop(draft_id)
            raise KeyError("草稿用到的记录变了或被删了，已删除")

    def _draft(self, draft_id):
        self._live(draft_id)
        cur = self._conn.execute("SELECT * FROM skill_drafts WHERE id=?", (draft_id,))
        return dict(zip((d[0] for d in cur.description), cur.fetchone()))

    def _files(self, draft_id, name):
        from megent.skills.pack import check_tree
        root = self._paths.skill_drafts_dir / draft_id / name
        if not root.exists():
            return {}
        check_tree(root)
        return {str(p.relative_to(root)): p.read_text(encoding="utf-8") for p in sorted(root.rglob("*")) if p.is_file()}

    def draft_view(self, draft_id):
        row = self._draft(draft_id)
        files = self._files(draft_id, row["name"]) if row["name"] else {}
        return {**{k: row[k] for k in ("id", "status", "name", "from_others", "error", "expires_at")},
                "files": files, "scripts": [p for p in files if p.startswith("scripts/")],
                **{k: json.loads(row[k]) for k in ("replacements", "flagged", "removed")}}

    def save(self, draft_id, files, drop_scripts=()):
        row = self._draft(draft_id)
        existing = self._files(draft_id, row["name"])
        if row["status"] not in {"ready", "exported"}:
            raise ValueError("草稿尚未准备好")
        for path, text in files.items():
            if path not in existing or not isinstance(text, str) or ".." in Path(path).parts:
                raise ValueError("只能修改草稿中已有的文本文件")
        for path in drop_scripts:
            if path not in existing or not path.startswith("scripts/"):
                raise ValueError("只能删除已有脚本")
        root = self._paths.skill_drafts_dir / draft_id / row["name"]
        for path, text in files.items():
            (root / path).write_text(text, encoding="utf-8")
        for path in drop_scripts:
            (root / path).unlink()
        dropped = sorted(set(json.loads(row["dropped_scripts"])) | set(drop_scripts))
        self._conn.execute("UPDATE skill_drafts SET updated_at=?,dropped_scripts=? WHERE id=?", (_iso(self._clock()), json.dumps(dropped), draft_id))

    def generate(self, draft_id, dest_dir: Path, *, confirmed: bool):
        from megent.skills.pack import find_packs
        row = self._draft(draft_id)
        if row["status"] not in {"ready", "exported"}:
            raise ValueError("草稿尚未准备好")
        files = self._files(draft_id, row["name"])
        scrubber = self._scrubber(row["drawer"])
        warnings = [w for path, text in files.items() for w in scrubber.check(path, text)]
        warnings.extend(w for path in files for w in scrubber.check(path, path))
        if warnings and not confirmed:
            return {"written": False, "warnings": warnings}
        root = self._paths.skill_drafts_dir / draft_id / row["name"]
        packs = find_packs(root)
        if len(packs) != 1 or packs[0].root != root:
            raise ValueError("导出草稿只能含一个技能包")
        name = packs[0].name
        dest_dir = Path(dest_dir).resolve()
        dest_dir.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix=".megent-export-", suffix=".zip", dir=dest_dir)
        os.close(fd)
        try:
            with zipfile.ZipFile(temp, "w", zipfile.ZIP_DEFLATED) as archive:
                for path, text in files.items():
                    archive.writestr(f"{name}/{path}", text)
            self._live(draft_id)
            index = 1
            while True:
                target = dest_dir / (f"{name}.zip" if index == 1 else f"{name}-{index}.zip")
                try:
                    os.link(temp, target)  # atomic, never replace a pre-existing export
                    break
                except FileExistsError:
                    index += 1
            try:
                with transaction(self._conn):
                    now = _iso(self._clock())
                    self._conn.execute("UPDATE skill_drafts SET status='exported',expires_at=NULL,updated_at=? WHERE id=?", (now, draft_id))
                    old = self._conn.execute("SELECT id FROM skill_exports WHERE draft_id=?", (draft_id,)).fetchone()
                    if old:
                        self._conn.execute("UPDATE skill_exports SET name=?,exported_at=? WHERE id=?", (name, now, old[0]))
                    else:
                        self._conn.execute("INSERT INTO skill_exports(id,draft_id,name,drawer,from_others,exported_at) VALUES (?,?,?,?,?,?)", (f"e_{secrets.token_hex(4)}", draft_id, name, row["drawer"], row["from_others"], now))
            except BaseException:
                target.unlink(missing_ok=True)
                raise
            return {"written": True, "path": str(target), "warnings": warnings}
        finally:
            Path(temp).unlink(missing_ok=True)

    def discard(self, draft_id):
        shutil.rmtree(self._paths.skill_drafts_dir / draft_id, ignore_errors=True)
        with transaction(self._conn):
            self._conn.execute("UPDATE skill_exports SET draft_id=NULL WHERE draft_id=?", (draft_id,))
            self._conn.execute("DELETE FROM skill_drafts WHERE id=?", (draft_id,))

    async def install_export(self, export_id, *, drawer, on_clash=None):
        from megent.skills.pack import find_packs
        if drawer not in {"work", "personal"}:
            raise ValueError("无效抽屉")
        export = self._conn.execute("SELECT draft_id,from_others FROM skill_exports WHERE id=?", (export_id,)).fetchone()
        if not export or export[0] is None:
            raise KeyError("草稿已删除")
        row = self._draft(export[0])
        info, = find_packs(self._paths.skill_drafts_dir / export[0] / row["name"])
        existing = self._store.by_name(drawer, info.name)
        name = info.name
        if existing:
            if on_clash == "replace":
                self._store.delete(existing["id"])
            elif on_clash == "keep_both":
                n = 2
                while self._store.by_name(drawer, f"{name}-{n}"):
                    n += 1
                name = f"{name}-{n}"
            else:
                raise ValueError("同名技能已存在，请选择替换或都保留")
        with transaction(self._conn):
            return self._store.add_in_txn(info, drawer=drawer, origin="export", origin_url=None,
                                          from_others=bool(export[1]), export_id=export_id, name=name)

    def sweep_expired(self):
        rows = [(did,) for did, expires in self._conn.execute("SELECT id,expires_at FROM skill_drafts WHERE expires_at IS NOT NULL")
                if datetime.fromisoformat(expires).timestamp() <= self._clock()]
        for (did,) in rows:
            self.discard(did)
        return len(rows)

    def _write_files(self, draft_id: str, name: str, files: dict[str, str]) -> None:
        import re
        if not re.fullmatch(r"d_[0-9a-f]{8}", draft_id):
            raise KeyError(draft_id)
        root = self._paths.skill_drafts_dir / draft_id
        shutil.rmtree(root, ignore_errors=True)
        pack = root / name
        pack.mkdir(parents=True, mode=0o700)
        os.chmod(root, 0o700)
        for rel, text in files.items():
            path = pack / rel
            if Path(rel).is_absolute() or ".." in Path(rel).parts or "\\" in rel:
                raise ValueError("unsafe generated path")
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.write_text(text, encoding="utf-8")
            path.chmod(0o600)
