"""首次导入的流水线（第 4.4 节第 1–5 步；第 4.3 节；附录 B 0018_import.sql）。

盘点 → 你确认 → 逐个解析（容器里）→ 分版本组 → 留考题 → 生成"改动"材料 → 试读一小批 → 你点"跑全部"
→ 提取其余（每份做完核一次花费）→ 一屏摘要 → 你点"出初稿"。

- 同一时间只有一个没结束的导入；改状态、起后台任务都在一个事务里先查再改，中间没有 await。
- 花钱的事先问你：试读之前不跑全部；实际花费超过门槛就停下发卡。
- 分组、提取作业一经建好就存进 import_chunks，崩溃重跑照用，做完的组不再调模型。
- 秘密只记位置和种类（secret_findings）；正文进材料库之前已由 MaterialStore 去掉。
- 日志只记编号、状态、数字和错误种类。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import re
import secrets
from collections.abc import Awaitable, Callable
from enum import StrEnum
from pathlib import Path, PurePosixPath

from megent.db import now_iso, transaction
from megent.distill.authorship import assign_authors
from megent.distill.inventory import (CALL_TOKENS, Inventory, Selection, _priced, display_path, estimate_files,
                                      resolve_path, scan, selected_files)
from megent.distill.parse import ParseFailed, ParseRunner
from megent.distill.versions import revision_segments, version_key, version_rank
from megent.exam.holdout import ExamBank, candidate_from
from megent.harness.limits import COST_GUARD
from megent.i18n import t
from megent.models.gateway import ModelUnavailable
from megent.logs import log_event
from megent.materials.store import Material, MaterialStore, Segment
from megent.memory.blocks import BLOCKS
from megent.memory.extract import Extractor, items_from_chunks
from megent.memory.index import IndexWorker
from megent.memory.recall import Recall, est_tokens
from megent.models.background import Spend, format_cost
from megent.outbox import Notifier, OutgoingKind
from megent.paths import Paths
from megent.personas import DEFAULT_PERSONA
from megent.hostrun.backend import confirm_within

log = logging.getLogger("megent.distill.pipeline")

TRIAL_FILES = 200
RELATED_LIMIT = 10
RELATED_QUERY_CHARS = 200
STOP_CONFIRM_S = 20.0
REVISIONS_SUFFIX = "#revisions"
# 名字里写着终稿、定稿、final（没有版本号也算）的，排在同一组的最后：通常它才是最新的（Task 19 的
# version_rank 只看版本号、日期、修改时间，会把"报告终稿"排在"报告v2"前面）
_FINAL = re.compile(r"(?<![a-z])(?:final|终稿|定稿)(?![a-z])", re.IGNORECASE)


class RunState(StrEnum):
    INVENTORIED = "inventoried"; PARSING = "parsing"; TRIAL = "trial"; TRIAL_DONE = "trial_done"
    FULL = "full"; PAUSED_COST = "paused_cost"; SUMMARY = "summary"; DRAFTING = "drafting"
    REVIEWING = "reviewing"; DONE = "done"; CANCELLED = "cancelled"; FAILED = "failed"


OPEN_STATES = frozenset(s for s in RunState if s not in (RunState.DONE, RunState.CANCELLED, RunState.FAILED))
# 后台在做事（花钱、占容器）的状态："停"只停这些；等你点卡的状态不动
ACTIVE_STATES = frozenset({RunState.PARSING, RunState.TRIAL, RunState.FULL, RunState.DRAFTING})
_CARD_STATE = {"import_trial": RunState.TRIAL_DONE, "import_cost": RunState.PAUSED_COST,
               "import_summary": RunState.SUMMARY}
_RECORD_LIVE = ("active", "guess", "disputed")


class ImportBusy(Exception):
    """阶段 1 只许一个没结束的导入；.run_id、.state 是正在跑的那一个。"""

    def __init__(self, run_id: str, state: str) -> None:
        super().__init__(f"import {run_id} is {state}")
        self.run_id = run_id
        self.state = str(state)


def _new_run_id() -> str:
    return "im_" + secrets.token_hex(4)


def _base_rel(rel: str) -> str:
    return rel[:-len(REVISIONS_SUFFIX)] if rel.endswith(REVISIONS_SUFFIX) else rel


def _name(rel: str) -> str:
    return PurePosixPath(_base_rel(rel)).name


def _rank(material: Material) -> tuple:
    stem = PurePosixPath(material.rel_path).stem
    return (_FINAL.search(stem) is not None, version_rank(material.rel_path, material.meta))


def _segments(chunks) -> list[Segment]:
    return [Segment(c.loc, c.role, c.text, c.author) for c in chunks]


def _spend_of(d: dict) -> Spend:
    return Spend(int(d.get("input_tokens", 0)), int(d.get("output_tokens", 0)), d.get("cost"), d.get("currency"))


class ImportPipeline:
    def __init__(self, conn, paths: Paths, settings, materials: MaterialStore, extractor: Extractor, bg,
                 notifier: Notifier, cards, exam: ExamBank, recall: Recall, index: IndexWorker,
                 parse_factory: Callable[[str], ParseRunner], user_home: Path = Path.home(),
                 write_draft: Callable[[str], Awaitable[None]] | None = None) -> None:
        self._conn = conn
        self._paths = paths
        self._settings = settings
        self._materials = materials
        self._extractor = extractor
        self._bg = bg
        self._notifier = notifier
        self._cards = cards
        self._exam = exam
        self._recall = recall
        self._index = index
        self._parse_factory = parse_factory
        self._user_home = user_home
        self._write_draft = write_draft
        self._job: asyncio.Task | None = None
        self._runner: ParseRunner | None = None
        self._runner_run: str | None = None
        self._unconfirmed_runners: dict[str, ParseRunner] = {}
        self._cancel_lock = asyncio.Lock()
        self._after: dict[str, tuple[str, RunState]] = {}     # 卡片编号 → 提交之后要起的阶段
        self._background: set[asyncio.Task] = set()
        for kind in _CARD_STATE:
            cards.on_answer(kind, self._on_card, self._after_card)

    # ---------- 小工具 ----------

    def _check_quarantine(self) -> None:
        if self._settings.get("system.quarantine"):
            raise RuntimeError("quarantine")

    def _busy(self) -> bool:
        return self._job is not None and not self._job.done()

    def _row(self, run_id: str) -> dict | None:
        r = self._conn.execute(
            "SELECT id, state, inventory, selection, estimate, trial_estimate, card_id, error, persona_id "
            "FROM import_runs WHERE id=?", (run_id,)).fetchone()
        if r is None:
            return None
        return {"id": r[0], "state": RunState(r[1]), "inventory": json.loads(r[2]),
                "selection": json.loads(r[3]) if r[3] else None, "estimate": json.loads(r[4]) if r[4] else None,
                "trial_estimate": json.loads(r[5]) if r[5] else None, "card_id": r[6], "error": r[7],
                "persona_id": r[8] or DEFAULT_PERSONA}

    def _run_persona(self, run_id: str) -> str:
        r = self._conn.execute("SELECT persona_id FROM import_runs WHERE id=?", (run_id,)).fetchone()
        return (r[0] or DEFAULT_PERSONA) if r is not None else DEFAULT_PERSONA

    def _open_run(self) -> dict | None:
        ph = ",".join("?" * len(OPEN_STATES))
        r = self._conn.execute(f"SELECT id FROM import_runs WHERE state IN ({ph}) "
                               "ORDER BY created_at DESC, rowid DESC LIMIT 1", tuple(OPEN_STATES)).fetchone()
        return self._row(r[0]) if r else None

    def _state(self, run_id: str) -> RunState | None:
        r = self._conn.execute("SELECT state FROM import_runs WHERE id=?", (run_id,)).fetchone()
        return RunState(r[0]) if r else None

    def _set_state(self, run_id: str, state: RunState, expect: RunState | None = None, **cols) -> bool:
        """调用方可以已在事务里。expect 给了就只在当前状态是它时改，返回改没改。"""
        sets = ", ".join(["state=?", "updated_at=?", *(f"{k}=?" for k in cols)])
        args = [str(state), now_iso(), *cols.values(), run_id]
        sql = f"UPDATE import_runs SET {sets} WHERE id=?"
        if expect is not None:
            sql += " AND state=?"
            args.append(str(expect))
        with transaction(self._conn):
            changed = self._conn.execute(sql, args).rowcount > 0
        if changed:
            log_event(log, "import.state", run_id=run_id, state=str(state))
        return changed

    def _enqueue(self, text_key: str, **params) -> int:
        return self._notifier.enqueue(None, OutgoingKind.TEXT, {"text_key": text_key, "params": params})

    async def _announce(self, *oids: int) -> None:
        for oid in oids:
            await self._notifier.announce(oid)

    async def _changed(self) -> None:
        try:
            await asyncio.wait_for(self._cards.push("home.changed", {}), self._notifier.push_timeout_s)
        except Exception as e:      # 推送出错只记日志：客户端下次打开会重新读
            log_event(log, "import.push_failed", error_type=type(e).__name__)

    def _later(self, *oids: int) -> None:
        """同步代码里入了箱的话：提交之后在后台推送，不等。"""
        async def go():
            await self._announce(*oids)
            await self._changed()
        try:
            task = asyncio.get_running_loop().create_task(go())
        except RuntimeError:
            self._notifier.wakeup.set()
            return
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def _spawn(self, run_id: str) -> None:
        """起后台任务。上一个还没完全收尾（例如卡刚发出去、还在推送）就排在它后面，绝不覆盖它。"""
        prev = self._job

        async def go():
            if prev is not None and not prev.done():
                await asyncio.gather(prev, return_exceptions=True)
            await self._guarded(run_id)
            await self._changed()

        self._job = asyncio.create_task(go())

    async def _guarded(self, run_id: str) -> None:
        try:
            while True:
                try:
                    phase = self._state(run_id)
                    if phase is RunState.PARSING:
                        await self._parse_stage(run_id)
                    elif phase in (RunState.TRIAL, RunState.FULL):
                        await self._extract_stage(run_id, phase)
                    elif phase is RunState.DRAFTING:
                        await self._drafting_stage(run_id)
                    break
                except ModelUnavailable as exc:
                    if exc.cause not in {"paused", "budget"}:
                        raise
                    # Back off even if the pause was cleared before this stage caught it.
                    await asyncio.sleep(5)
                    while self._settings.get("system.paused_all"):
                        await asyncio.sleep(5)

        except Exception as e:      # 取消（CancelledError）不在这里：照常往外抛
            log_event(log, "import.failed", run_id=run_id, error_type=type(e).__name__)
            ph = ",".join("?" * len(ACTIVE_STATES))
            with transaction(self._conn):
                changed = self._conn.execute(
                    f"UPDATE import_runs SET state='failed', error=?, updated_at=? WHERE id=? AND state IN ({ph})",
                    (type(e).__name__, now_iso(), run_id, *ACTIVE_STATES)).rowcount > 0
                oid = self._enqueue("import.failed", reason=t("task.reason.internal_error")) if changed else None
            await self._stop_runner()
            if oid is not None:
                await self._announce(oid)

    async def _stop_runner(self) -> None:
        runner, run_id = self._runner, self._runner_run
        if runner is None or run_id is None:
            return
        if await confirm_within(runner.stop(), STOP_CONFIRM_S, "import.parse_stop"):
            self._unconfirmed_runners.pop(run_id, None)
        else:
            self._unconfirmed_runners[run_id] = runner
            log_event(log, "import.parse_stop_unconfirmed", run_id=run_id)
        self._runner, self._runner_run = None, None

    def _files(self, run_id: str, where: str = "", args: tuple = ()) -> list[dict]:
        rows = self._conn.execute(
            f"SELECT rel_path, source_no, phase, status, material_id, error FROM import_files WHERE run_id=? {where} "
            "ORDER BY rel_path", (run_id, *args)).fetchall()
        return [{"rel": r[0], "source_no": r[1], "phase": r[2], "status": r[3], "material_id": r[4],
                 "error": r[5]} for r in rows]

    def _set_file(self, run_id: str, rel: str, status: str, **cols) -> None:
        sets = ", ".join(["status=?", *(f"{k}=?" for k in cols)])
        with transaction(self._conn):
            self._conn.execute(f"UPDATE import_files SET {sets} WHERE run_id=? AND rel_path=?",
                               (status, *cols.values(), run_id, rel))

    # ---------- 盘点 ----------

    def new_run(self) -> tuple[str, Inventory]:
        self._check_quarantine()
        current = self._open_run()
        if current is not None and current["state"] is not RunState.INVENTORIED:
            raise ImportBusy(current["id"], current["state"])
        inv = scan(self._paths.import_dir, self._user_home, work_words=self._settings.get("drawers.work_words"),
                   picked=self._settings.get("import.folders"))          # 只看名字和大小，在事务外做
        inv_json = inv.to_json(self._settings)
        files = sum(len(s.files) for s in inv.sources if s.default_selected)
        now = now_iso()
        with transaction(self._conn):
            current = self._open_run()
            if current is not None and current["state"] is not RunState.INVENTORIED:
                raise ImportBusy(current["id"], current["state"])
            if current is not None:
                run_id = current["id"]
                self._conn.execute("UPDATE import_runs SET inventory=?, updated_at=? WHERE id=?",
                                   (json.dumps(inv_json, ensure_ascii=False), now, run_id))
            else:
                run_id = _new_run_id()
                self._conn.execute(
                    "INSERT INTO import_runs (id, state, inventory, created_at, updated_at) VALUES (?,?,?,?,?)",
                    (run_id, str(RunState.INVENTORIED), json.dumps(inv_json, ensure_ascii=False), now, now))
            oid = self._enqueue("import.inventory_ready", sources=len(inv.sources), files=files,
                                cost=inv_json["total_estimate"])
        log_event(log, "import.inventoried", run_id=run_id, sources=len(inv.sources), files=files)
        self._later(oid)
        return run_id, inv

    # ---------- 确认 ----------

    async def confirm(self, run_id: str, sel: Selection, *, persona_id: str = DEFAULT_PERSONA) -> None:
        self._check_quarantine()
        # 第 0–5 步：一个事务，中间没有 await。连点两次"开始"，第二次一定看到 parsing
        with transaction(self._conn):
            row = self._row(run_id)
            if row is None:
                raise KeyError(run_id)
            if row["state"] is not RunState.INVENTORIED or self._busy():
                raise ImportBusy(row["id"], row["state"])
            other = self._open_run()
            if other is not None and other["id"] != run_id:
                raise ImportBusy(other["id"], other["state"])
            first = row["trial_estimate"] is None
            # 1. 存选择、并名字（只有默认人格才写 profile.names）
            previous = Selection.from_json(row["selection"]) if row["selection"] is not None else None
            if persona_id == DEFAULT_PERSONA:
                previous_names = self._settings.get("profile.names")
                self._merge_names(sel.names)
                names_changed = previous_names != self._settings.get("profile.names")
            else:
                names_changed = previous is not None and (
                    previous.names != sel.names or row["persona_id"] != persona_id
                )
            # 2. 按这次的选择重新核定
            inv = Inventory.from_json(row["inventory"])
            wanted = {rel: (src, kind, size, drawer, mine)
                      for src, rel, kind, size, drawer, mine in selected_files(inv, sel)}
            old_mine = set(previous.mine) if previous is not None else set()
            new_rels = self._reconcile(run_id, wanted, old_mine, names_changed=names_changed)
            self._conn.execute("UPDATE import_runs SET selection=?, persona_id=? WHERE id=?",
                               (json.dumps(sel.to_json(), ensure_ascii=False), persona_id, run_id))
            # 3. 试读还是全部
            trial_rels = self._sample_trial(run_id, new_rels, wanted) if first else []
            # 4. 估费
            est = self._estimate(run_id, wanted, with_trial=first)
            trial_est = estimate_files(((wanted[r][1], wanted[r][2]) for r in trial_rels), self._settings) \
                if first else None
            cols = {"estimate": json.dumps(est)}
            if trial_est is not None:
                cols["trial_estimate"] = json.dumps({"input_tokens": trial_est.input_tokens,
                                                     "output_tokens": trial_est.output_tokens,
                                                     "cost": trial_est.cost, "currency": trial_est.currency})
            # 5.
            self._set_state(run_id, RunState.PARSING, **cols)
        log_event(log, "import.confirmed", run_id=run_id, files=len(wanted), new=len(new_rels),
                  trial=len(trial_rels))
        self._spawn(run_id)
        await self._changed()

    def _merge_names(self, names: list[str]) -> None:
        merged = list(self._settings.get("profile.names"))
        for n in names:
            n = n.strip() if isinstance(n, str) else ""
            if n and len(n) <= 50 and n not in merged:
                merged.append(n)
        self._settings.set("profile.names", merged[:20])

    def _reconcile(self, run_id: str, wanted: dict, old_mine: set[int], *, names_changed: bool) -> list[str]:
        """调用方已在事务里。返回新写的行。"""
        existing = {f["rel"]: f for f in self._files(run_id)}
        new_rels = []
        for rel, (src, _, _, _, _) in wanted.items():
            if rel not in existing:
                self._conn.execute("INSERT INTO import_files (run_id, rel_path, source_no, phase, status) "
                                   "VALUES (?,?,?,'full','pending')", (run_id, rel, src))
                new_rels.append(rel)
        changed_materials = set()
        revisions = []
        for rel, f in existing.items():
            if rel.endswith(REVISIONS_SUFFIX):
                revisions.append(f)
                continue
            keep = rel in wanted
            if keep and wanted[rel][0] != f["source_no"]:      # 重新盘点后来源编号可能变了
                self._conn.execute("UPDATE import_files SET source_no=? WHERE run_id=? AND rel_path=?",
                                   (wanted[rel][0], run_id, rel))
            mid = f["material_id"]
            material = self._materials.get(mid) if mid is not None else None
            if not keep and f["status"] not in ("extracted", "skipped"):
                self._set_file(run_id, rel, "skipped")
                if material is not None:
                    changed_materials.add(mid)
                    self._discard_unused(run_id, material)
            elif keep and f["status"] in ("parsed", "superseded", "paused", "skipped"):
                _, _, _, drawer, mine = wanted[rel]
                if material is not None and material.status == "held_out":
                    self._set_file(run_id, rel, "held_out")
                    continue
                if (f["status"] == "skipped" or material is None or material.drawer != drawer
                        or (f["source_no"] in old_mine) != mine or names_changed):
                    if material is not None:
                        changed_materials.add(mid)
                        self._discard_unused(run_id, material)
                    self._set_file(run_id, rel, "pending", error=None)
        for f in revisions:
            rel, mid = f["rel"], f["material_id"]
            if mid is None or f["status"] == "extracted":
                continue
            material = self._materials.get(mid)
            if (_base_rel(rel) not in wanted or f["status"] == "skipped"
                    or changed_materials.intersection(material.meta.get("derived_from", []))):
                self._discard_unused(run_id, material)
                self._conn.execute("DELETE FROM import_files WHERE run_id=? AND rel_path=?", (run_id, rel))
        return new_rels

    def _discard_unused(self, run_id: str, material: Material) -> None:
        if material.status == "held_out" or self._conn.execute(
            "SELECT 1 FROM memory_sources WHERE material_id=? UNION ALL "
            "SELECT 1 FROM import_files WHERE material_id=? AND (run_id<>? OR status='extracted') LIMIT 1",
            (material.id, material.id, run_id)).fetchone():
            return
        self._materials.delete(material.id)

    def _sample_trial(self, run_id: str, rels: list[str], wanted: dict) -> list[str]:
        """按来源的文件数比例抽 TRIAL_FILES 个，每个来源至少 1 个，种子是导入编号。调用方已在事务里。"""
        by_source: dict[int, list[str]] = {}
        for rel in sorted(rels):
            by_source.setdefault(wanted[rel][0], []).append(rel)
        total = sum(len(v) for v in by_source.values())
        rng = random.Random(run_id)
        chosen: list[str] = []
        for src in sorted(by_source):
            files = by_source[src]
            n = min(len(files), max(1, round(TRIAL_FILES * len(files) / total)))
            chosen += rng.sample(files, n)
        for rel in chosen:
            self._conn.execute("UPDATE import_files SET phase='trial' WHERE run_id=? AND rel_path=?", (run_id, rel))
        return sorted(chosen)

    def _estimate(self, run_id: str, wanted: dict, *, with_trial: bool) -> dict:
        """还要提取的文件（pending、parsed）的估计；门槛 = COST_GUARD × (已经花的 + 新的估计)。"""
        todo = [f["rel"] for f in self._files(run_id, "AND status IN ('pending','parsed')")]
        est = estimate_files(((wanted[r][1], wanted[r][2]) for r in todo if r in wanted), self._settings)
        spent = self._bg.spent(f"import:{run_id}:")
        cost_guard = None
        if est.cost is not None and spent.cost is not None and (spent.currency in (None, est.currency)):
            cost_guard = COST_GUARD * (spent.cost + est.cost)
        elif est.cost is not None and spent.input_tokens + spent.output_tokens == 0:
            cost_guard = COST_GUARD * est.cost
        tokens_guard = COST_GUARD * (spent.input_tokens + spent.output_tokens + est.input_tokens + est.output_tokens)
        return {"input_tokens": est.input_tokens, "output_tokens": est.output_tokens, "cost": est.cost,
                "currency": est.currency, "guard": {"cost": cost_guard, "tokens": tokens_guard},
                "with_trial": with_trial}

    # ---------- 解析 ----------

    async def _parse_stage(self, run_id: str) -> None:
        row = self._row(run_id)
        if row is None or row["state"] is not RunState.PARSING:
            return
        persona_id = row["persona_id"]
        sel = Selection.from_json(row["selection"])
        inv = Inventory.from_json(row["inventory"])
        wanted = {rel: (src, kind, size, drawer, mine)
                  for src, rel, kind, size, drawer, mine in selected_files(inv, sel)}
        names = list(self._settings.get("profile.names")) if persona_id == DEFAULT_PERSONA else list(sel.names)
        pending = self._files(run_id, "AND status='pending'")
        if pending:
            previous = self._unconfirmed_runners.get(run_id)
            if previous is not None:
                self._runner, self._runner_run = previous, run_id
                await self._stop_runner()
                if run_id in self._unconfirmed_runners:
                    raise RuntimeError("previous parse runner not stopped")
            # 出错时由 _guarded 停容器；"停"（取消）时容器交给 StopController，这里不等
            runner = self._parse_factory(run_id)
            self._runner, self._runner_run = runner, run_id
            await runner.start()
            for f in pending:
                if self._state(run_id) is not RunState.PARSING:
                    break
                await self._parse_one(run_id, runner, f, wanted, names, persona_id=persona_id, roots=inv.roots)
            await self._stop_runner()
            if self._state(run_id) is not RunState.PARSING:
                return
        with_trial = bool((row["estimate"] or {}).get("with_trial"))
        self._group_versions(run_id, hold_exam=with_trial and persona_id == DEFAULT_PERSONA)
        while self._index.run_once() > 0:          # held_out 的段落就此从索引里删掉
            pass
        nxt = RunState.TRIAL if with_trial else RunState.FULL
        if not self._set_state(run_id, nxt, expect=RunState.PARSING):
            return
        await self._changed()
        await self._extract_stage(run_id, nxt)

    async def _parse_one(self, run_id: str, runner: ParseRunner, f: dict, wanted: dict, names: list[str], *,
                         persona_id: str = DEFAULT_PERSONA, roots: dict[str, str] | None = None) -> None:
        rel = f["rel"]
        if rel not in wanted or rel.endswith(REVISIONS_SUFFIX):
            self._set_file(run_id, rel, "skipped")
            return
        src, kind, _, drawer, mine = wanted[rel]
        try:
            path = resolve_path(self._paths.import_dir, self._user_home, rel, roots)
        except ValueError:
            self._set_file(run_id, rel, "failed", error="bad path")
            return
        parsed = await runner.parse(path, kind)
        if isinstance(parsed, ParseFailed) or parsed.snapshot is None:
            error = parsed.error.split(":", 1)[0][:80] if isinstance(parsed, ParseFailed) else "no file snapshot"
            self._set_file(run_id, rel, "failed", error=error)
            return
        fp, size = parsed.snapshot.fingerprint, parsed.snapshot.size
        authored = assign_authors(parsed, names, mine)
        meta = dict(parsed.meta) if isinstance(parsed.meta, dict) else {}
        if parsed.email is not None:
            meta["email"] = parsed.email
        if parsed.truncated:
            meta["truncated"] = True
        draft = Material("", rel, src, drawer, authored.author_class, kind, fp, size, "active", meta)
        cand = candidate_from(draft, authored.segments)
        if cand is not None:
            meta["exam_group"], meta["exam_kind"] = cand.group_key, cand.kind
        with transaction(self._conn):
            held = persona_id == DEFAULT_PERSONA and self._exam.guard_import(fp, (parsed.email or {}).get("message_id"))
            res = self._materials.add(rel_path=rel, source_no=src, drawer=drawer, author_class=authored.author_class,
                                      kind=kind, fingerprint=fp, size=size, meta=meta, segments=authored.segments,
                                      held_out=held, refresh_authorship=f["material_id"] is not None,
                                      persona=persona_id)
            status = self._materials.get(res.material_id).status
            if res.paused or status == "paused":
                file_status = "paused"
            elif status == "held_out":
                file_status = "held_out"
            elif self._conn.execute("SELECT 1 FROM import_files WHERE material_id=? AND status='extracted'",
                                    (res.material_id,)).fetchone():
                file_status = "extracted"          # 以前的导入已经提取过同一份材料：不再花钱
            else:
                file_status = "parsed"
            self._conn.execute("DELETE FROM secret_findings WHERE run_id=? AND rel_path=?", (run_id, rel))
            at = now_iso()
            for loc, finding in res.findings:
                self._conn.execute("INSERT INTO secret_findings (run_id, rel_path, loc, kind, at) VALUES (?,?,?,?,?)",
                                   (run_id, rel, loc, finding.kind, at))
            self._set_file(run_id, rel, file_status, material_id=res.material_id, error=None)
            oid = self._enqueue("material.relearn_paused", name=_name(rel)) if file_status == "paused" else None
        if oid is not None:
            await self._announce(oid)

    # ---------- 版本组、考题、改动材料 ----------

    def _version_groups(self, run_id: str) -> tuple[list[list[Material]], set[str]]:
        """这次导入里你写的材料（加上以前导入里 version_key 相同、还在用的你写的材料），按版本分组、排好先后。
        返回 (组列表, 这次导入的材料编号)。"""
        files = self._files(run_id, "AND material_id IS NOT NULL AND status IN "
                                    "('parsed','extracted','held_out','superseded','paused')")
        mine: dict[str, Material] = {}
        for f in files:
            if f["rel"].endswith(REVISIONS_SUFFIX):
                continue
            try:
                m = self._materials.get(f["material_id"])
            except KeyError:
                continue
            if m.author_class == "user" and m.kind != "revision" and m.status in ("active", "held_out", "paused",
                                                                                 "replaced"):
                mine[m.id] = m
        groups: dict[tuple[str, str], list[Material]] = {}
        for m in mine.values():
            groups.setdefault((m.drawer, version_key(m.rel_path)), []).append(m)
        run_ids = set(mine)
        if groups:
            for r in self._conn.execute(
                    "SELECT id FROM materials WHERE persona_id=(SELECT persona_id FROM import_runs WHERE id=?) "
                    "AND status='active' AND author_class='user' AND kind<>'revision'", (run_id,)):
                if r[0] in run_ids:
                    continue
                m = self._materials.get(r[0])
                key = (m.drawer, version_key(m.rel_path))
                if key in groups and not m.rel_path.endswith(REVISIONS_SUFFIX):
                    groups[key].append(m)
        out = [sorted(g, key=_rank) for _, g in sorted(groups.items())]
        return out, run_ids

    def _group_versions(self, run_id: str, *, hold_exam: bool) -> None:
        """顺序不能反：先分组，再留考题，最后才生成"改动"材料、把旧版本标成取代。"""
        groups, run_ids = self._version_groups(run_id)
        with transaction(self._conn):
            # 兼容旧版导入在写入题目后、留出全部版本前中断的情况。
            items = dict(self._conn.execute(
                "SELECT i.material_id, i.id FROM exam_items i WHERE i.status='active' AND i.material_id IN "
                "(SELECT material_id FROM import_files WHERE run_id=?)", (run_id,)))
            for group in groups:
                for material in group:
                    if material.id in items:
                        self._hold_exam_group(items[material.id], group)
            if hold_exam and not items:
                self._hold_out_exam(run_id, groups, run_ids)
            self._mark_held(run_id)
        for g in groups:
            fresh = [self._materials.get(m.id) for m in g]
            if any(m.status == "held_out" for m in fresh):
                continue                                # 考题那一组：改前、改后的文字不进任何材料
            latest = fresh[-1]
            if latest.id not in run_ids:
                for old in fresh[:-1]:
                    if old.id in run_ids:
                        self._supersede(run_id, old, latest, run_ids)
                continue
            if len(fresh) >= 2 and not any(m.status == "paused" for m in fresh):
                self._add_revisions(run_id, fresh)
            for old in fresh[:-1]:
                self._supersede(run_id, old, latest, run_ids)

    def _hold_out_exam(self, run_id: str, groups: list[list[Material]], run_ids: set[str]) -> None:
        cands, by_material = [], {}
        for g in groups:
            if any(m.id not in run_ids for m in g):
                continue                                # 组里有以前导入、可能已经学过的版本：不出题
            latest = self._materials.get(g[-1].id)
            if latest.status != "active":
                continue
            c = candidate_from(latest, _segments(self._materials.chunks(latest.id)))
            if c is not None:
                cands.append(c)
                by_material[latest.id] = g
        chosen = ExamBank(self._conn, self._materials, seed=run_id).choose(cands)
        for c in chosen:
            ids = self._exam.hold_out([c])
            if not ids:
                continue
            self._hold_exam_group(ids[0], by_material[c.material_id])
        log_event(log, "import.exam_held", run_id=run_id, candidates=len(cands), chosen=len(chosen))

    def _hold_exam_group(self, item_id: str, group: list[Material]) -> None:
        fps, msg_ids = [], []
        for material in group:
            fps.append(material.fingerprint)
            email = material.meta.get("email")
            if isinstance(email, dict) and email.get("message_id"):
                msg_ids.append(email["message_id"])
        self._exam.link_files(item_id, fps, msg_ids)       # 同一指纹的副本也一并留出

    def _mark_held(self, run_id: str) -> None:
        with transaction(self._conn):
            self._conn.execute(
                "UPDATE import_files SET status='held_out' WHERE run_id=? AND status IN ('parsed','superseded') "
                "AND material_id IN (SELECT id FROM materials WHERE status='held_out')", (run_id,))

    def _add_revisions(self, run_id: str, versions: list[Material]) -> None:
        latest = versions[-1]
        rev_rel = latest.rel_path + REVISIONS_SUFFIX
        if self._conn.execute("SELECT 1 FROM import_files WHERE run_id=? AND rel_path=?",
                              (run_id, rev_rel)).fetchone():
            return
        segs: list[Segment] = []
        for a, b in zip(versions, versions[1:]):
            segs += revision_segments(_segments(self._materials.chunks(a.id)), _segments(self._materials.chunks(b.id)),
                                      _name(a.rel_path), _name(b.rel_path))
        if not segs:
            return
        row = self._conn.execute("SELECT phase, source_no FROM import_files WHERE run_id=? AND material_id=?",
                                 (run_id, latest.id)).fetchone()
        phase, source_no = (row[0], row[1]) if row else ("full", latest.source_no or 0)
        body = "\n".join(s.text for s in segs)
        res = self._materials.add(rel_path=rev_rel, source_no=latest.source_no, drawer=latest.drawer,
                                  author_class="user", kind="revision",
                                  fingerprint=hashlib.sha256(body.encode("utf-8")).hexdigest(), size=len(body),
                                  meta={}, segments=segs, derived_from=[m.id for m in versions],
                                  persona=latest.persona_id)
        if res.paused:
            self._later(self._enqueue("material.relearn_paused", name=_name(latest.rel_path)))
            return
        with transaction(self._conn):
            self._conn.execute("INSERT INTO import_files (run_id, rel_path, source_no, phase, status, material_id) "
                               "VALUES (?,?,?,?,'parsed',?)", (run_id, rev_rel, source_no, phase, res.material_id))

    def _supersede(self, run_id: str, old: Material, latest: Material, run_ids: set[str]) -> None:
        """旧版本不当现在的观点学。"""
        if old.id not in run_ids:
            self._materials.replace_version(old.id, latest.id)     # 以前导入的：引用它的记录改成待复核
            return
        row = self._conn.execute("SELECT rel_path, status FROM import_files WHERE run_id=? AND material_id=?",
                                 (run_id, old.id)).fetchone()
        if row is None or row[1] not in ("parsed", "extracted"):
            return
        with transaction(self._conn):
            self._materials.replace_version(old.id, latest.id)
            self._set_file(run_id, row[0], "superseded")
            # 旧版本那一份"改动"材料（换了更新的一版）还没提取的，也不学
            rev = self._conn.execute("SELECT material_id FROM import_files WHERE run_id=? AND rel_path=? "
                                     "AND status='parsed'", (run_id, old.rel_path + REVISIONS_SUFFIX)).fetchone()
            if rev is not None:
                self._materials.set_status(rev[0], "replaced")
                self._set_file(run_id, old.rel_path + REVISIONS_SUFFIX, "superseded")

    # ---------- 提取 ----------

    async def _extract_stage(self, run_id: str, phase: RunState) -> None:
        if self._state(run_id) is not phase:
            return
        if phase is RunState.TRIAL:
            todo = self._files(run_id, "AND status='parsed' AND phase='trial'")
            oid = self._enqueue("import.trial_started", files=len(todo))
            await self._announce(oid)
        else:
            todo = self._files(run_id, "AND status='parsed'")
        for f in todo:
            if self._state(run_id) is not phase:
                return
            await self._extract_file(run_id, phase, f["rel"], f["material_id"])
            if phase is RunState.FULL and await self._cost_guard(run_id):
                return
        if phase is RunState.TRIAL:
            await self._finish_trial(run_id)
        else:
            await self._finish_full(run_id)

    async def _extract_file(self, run_id: str, phase: RunState, rel: str, material_id: str) -> None:
        try:
            material = self._materials.get(material_id)
        except KeyError:
            self._set_file(run_id, rel, "skipped")
            return
        if material.status != "active" or not self._materials.is_live(material_id, None):
            # 留出、暂停学习、被新版本取代、删了的都不提取
            status = {"held_out": "held_out", "paused": "paused", "replaced": "superseded"}.get(material.status,
                                                                                               "skipped")
            if material.status == "active":
                status = "held_out"                    # 指纹挂在考题上
            self._set_file(run_id, rel, status)
            return
        row = self._row(run_id)
        persona_id = row["persona_id"] if row is not None else material.persona_id
        sel = Selection.from_json(row["selection"]) if (row and row["selection"]) else None
        extract_names = None if persona_id == DEFAULT_PERSONA else (list(sel.names) if sel is not None else [])
        groups = self._chunk_groups(run_id, material_id)
        job_label = f"import:{run_id}:{phase}"
        for group_no, chunk_ids, job_id, status in groups:
            if status == "done":
                continue
            if self._state(run_id) is not phase:
                return
            if phase is RunState.FULL and self._extractor.needs_model(job_id) and await self._cost_guard(run_id):
                return
            chunks = [c for c in (self._materials.chunk(i) for i in chunk_ids) if c is not None]
            material = self._materials.get(material_id)
            items = items_from_chunks(material, chunks)
            queries = [c.text[:RELATED_QUERY_CHARS] for c in chunks if c.text.strip()]
            related = self._recall.memory_hits(material.drawer, queries, persona=persona_id)[:RELATED_LIMIT] if queries else []
            await self._extractor.run(job_id, mode="material", items=items, related=related, drawer=material.drawer,
                                      ask_guesses=False, job_label=job_label, persona=persona_id, names=extract_names)
            with transaction(self._conn):
                self._conn.execute("UPDATE import_chunks SET status='done' WHERE run_id=? AND material_id=? "
                                   "AND group_no=?", (run_id, material_id, group_no))
        self._set_file(run_id, rel, "extracted")

    def _chunk_groups(self, run_id: str, material_id: str) -> list[tuple[int, list[int], str, str]]:
        """分组只做一次，分完就存；已经有行的照库里的来，不重新分、不新建作业。"""
        def saved():
            return [(r[0], json.loads(r[1]), r[2], r[3]) for r in self._conn.execute(
                "SELECT group_no, chunk_ids, job_id, status FROM import_chunks WHERE run_id=? AND material_id=? "
                "ORDER BY group_no", (run_id, material_id))]
        rows = saved()
        if rows:
            return rows
        groups: list[list[int]] = []
        size = 0
        for c in self._materials.chunks(material_id):
            n = est_tokens(c.text)
            if groups and size + n <= CALL_TOKENS:
                groups[-1].append(c.id)
                size += n
            else:
                groups.append([c.id])
                size = n
        with transaction(self._conn):
            for no, ids in enumerate(groups):
                job_id = self._extractor.new_job("material", material_id)
                self._conn.execute("INSERT INTO import_chunks (run_id, material_id, group_no, chunk_ids, job_id, status) "
                                   "VALUES (?,?,?,?,?,'pending')", (run_id, material_id, no, json.dumps(ids), job_id))
        return saved()

    # ---------- 花钱 ----------

    def _over_guard(self, run_id: str) -> tuple[bool, Spend, dict]:
        est = self._row(run_id)["estimate"] or {}
        guard = est.get("guard") or {}
        actual = self._bg.spent(f"import:{run_id}:")
        if guard.get("cost") is not None and actual.cost is not None and actual.currency == est.get("currency"):
            over = actual.cost > guard["cost"]
        else:                                           # 算不出钱：比输入加输出的 token 合计
            over = actual.input_tokens + actual.output_tokens > guard.get("tokens", 0)
        return over, actual, est

    async def _cost_guard(self, run_id: str) -> bool:
        over, actual, est = self._over_guard(run_id)
        if not over:
            return False
        with transaction(self._conn):
            if self._state(run_id) is not RunState.FULL:
                return True
            text = self._enqueue("import.cost_paused", actual=format_cost(actual), estimate=format_cost(_spend_of(est)))
            cid, card = self._cards.create_in_txn(
                None, "import_cost", {"text_key": "import.state.paused_cost"},
                [self._option("continue", "import.continue"), self._option("stop", "import.stop")],
                data={"run_id": run_id})
            self._set_state(run_id, RunState.PAUSED_COST, card_id=cid)
        log_event(log, "import.cost_paused", run_id=run_id, tokens=actual.input_tokens + actual.output_tokens)
        await self._announce(text, card)
        return True

    @staticmethod
    def _option(oid: str, key: str):
        from megent.cards import CardOption
        return CardOption(oid, label_key=key)

    # ---------- 试读做完、一屏摘要 ----------

    def _record_counts(self, run_id: str, where: str = "", args: tuple = ()) -> tuple[int, int]:
        ph = ",".join("?" * len(_RECORD_LIVE))
        r = self._conn.execute(
            f"SELECT count(DISTINCT r.id), count(DISTINCT CASE WHEN r.status='guess' THEN r.id END) "
            f"FROM memory_records r JOIN memory_sources s ON s.record_id=r.id "
            f"WHERE r.status IN ({ph}) AND s.material_id IN "
            f"(SELECT material_id FROM import_files WHERE run_id=? AND material_id IS NOT NULL {where})",
            (*_RECORD_LIVE, run_id, *args)).fetchone()
        return r[0] or 0, r[1] or 0

    async def _finish_trial(self, run_id: str) -> None:
        row = self._row(run_id)
        est, trial = row["estimate"] or {}, row["trial_estimate"] or {}
        actual = self._bg.spent(f"import:{run_id}:trial")

        def scale(a: int, full: int, part: int) -> int:
            return round(a * full / part) if part else a

        p_in = scale(actual.input_tokens, est.get("input_tokens", 0), trial.get("input_tokens", 0))
        p_out = scale(actual.output_tokens, est.get("output_tokens", 0), trial.get("output_tokens", 0))
        p = _priced(self._settings, p_in, p_out)
        projected = Spend(p_in, p_out, p.cost, p.currency)
        files = self._conn.execute("SELECT count(*) FROM import_files WHERE run_id=? AND phase='trial' "
                                   "AND status='extracted'", (run_id,)).fetchone()[0]
        records, guesses = self._record_counts(run_id, "AND phase='trial'")
        with transaction(self._conn):
            if self._state(run_id) is not RunState.TRIAL:
                return
            text = self._enqueue("import.trial_done", files=files, records=records, guesses=guesses,
                                 actual=format_cost(actual), projected=format_cost(projected),
                                 estimate=format_cost(_spend_of(est)))
            cid, card = self._cards.create_in_txn(
                None, "import_trial", {"text_key": "import.card_trial"},
                [self._option("run_all", "import.run_all"), self._option("adjust", "import.adjust")],
                data={"run_id": run_id})
            self._set_state(run_id, RunState.TRIAL_DONE, card_id=cid)
        await self._announce(text, card)

    def _summary_text(self, run_id: str) -> str:
        ph = ",".join("?" * len(_RECORD_LIVE))
        rows = self._conn.execute(
            f"SELECT DISTINCT r.id, r.block, r.status, s.material_id, m.author_class FROM memory_records r "
            f"JOIN memory_sources s ON s.record_id=r.id JOIN materials m ON m.id=s.material_id "
            f"WHERE r.status IN ({ph}) AND s.material_id IN "
            f"(SELECT material_id FROM import_files WHERE run_id=? AND material_id IS NOT NULL)",
            (*_RECORD_LIVE, run_id)).fetchall()
        active_subs = {r[0] for r in self._conn.execute(
            "SELECT DISTINCT sub_item FROM memory_records "
            "WHERE persona_id=(SELECT persona_id FROM import_runs WHERE id=?) "
            "AND status='active' AND sub_item IS NOT NULL", (run_id,))}
        lines = [t("import.summary_header")]
        disputed = set()
        for block, subs in BLOCKS.items():
            recs = {r[0]: r[2] for r in rows if r[1] == block}
            mats = {r[3]: r[4] for r in rows if r[1] == block}
            covered = sum(1 for s in subs if s in active_subs)
            lines.append(t("import.summary_block", block=t(f"map.{block}"), records=len(recs),
                           guesses=sum(1 for st in recs.values() if st == "guess"), materials=len(mats),
                           mine=sum(1 for a in mats.values() if a == "user"),
                           thin=t("import.summary_thin") if covered * 2 < len(subs) else ""))
            disputed |= {rid for rid, st in recs.items() if st == "disputed"}
        if disputed:
            lines.append(t("import.summary_conflicts", count=len(disputed)))
        n_secrets = self._conn.execute("SELECT count(*) FROM secret_findings WHERE run_id=?", (run_id,)).fetchone()[0]
        if n_secrets:
            lines.append(t("import.summary_secrets", count=n_secrets))
        return "\n".join(lines)

    async def _finish_full(self, run_id: str) -> None:
        text_body = self._summary_text(run_id)          # 只用程序算，不调模型
        with transaction(self._conn):
            if self._state(run_id) is not RunState.FULL:
                return
            text = self._notifier.enqueue(None, OutgoingKind.TEXT, {"text": text_body})
            cid, card = self._cards.create_in_txn(
                None, "import_summary", {"text_key": "import.card_summary"},
                [self._option("draft", "import.draft"), self._option("read_more", "import.read_more")],
                data={"run_id": run_id})
            self._set_state(run_id, RunState.SUMMARY, card_id=cid)
        await self._announce(text, card)

    async def _drafting_stage(self, run_id: str) -> None:
        if self._state(run_id) is not RunState.DRAFTING:
            return
        if self._write_draft is not None:
            await self._write_draft(run_id)
        else:
            log_event(log, "import.no_draft_writer", run_id=run_id)
        self._set_state(run_id, RunState.REVIEWING, expect=RunState.DRAFTING)

    # ---------- 卡片 ----------

    def _on_card(self, card, option: str) -> list[int]:
        """作答的事务里只改状态；提交之后由 _after_card 起后台任务。"""
        run_id = card.data.get("run_id")
        row = self._row(run_id) if isinstance(run_id, str) else None
        if row is None or row["card_id"] != card.id or row["state"] is not _CARD_STATE.get(card.kind):
            return []
        oids: list[int] = []
        match card.kind, option:
            case ("import_trial", "run_all") | ("import_cost", "continue"):
                cols = {}
                if card.kind == "import_cost":           # 你点了"继续"：门槛翻倍
                    est = row["estimate"] or {}
                    guard = dict(est.get("guard") or {})
                    guard = {k: (v * 2 if v is not None else None) for k, v in guard.items()}
                    cols["estimate"] = json.dumps({**est, "guard": guard})
                self._set_state(run_id, RunState.FULL, card_id=None, **cols)
                self._after[card.id] = (run_id, RunState.FULL)
            case ("import_trial", "adjust") | ("import_summary", "read_more"):
                self._set_state(run_id, RunState.INVENTORIED, card_id=None)
                oids.append(self._enqueue("import.read_more_hint"))
            case "import_cost", "stop":
                self._set_state(run_id, RunState.CANCELLED, card_id=None)
                oids.append(self._enqueue("import.cancelled"))
            case "import_summary", "draft":
                self._set_state(run_id, RunState.DRAFTING, card_id=None)
                self._after[card.id] = (run_id, RunState.DRAFTING)
        return oids

    def _after_card(self, card, option: str) -> None:
        nxt = self._after.pop(card.id, None)
        if nxt is not None:
            run_id, state = nxt
            self._start_stage(run_id, state)
        else:
            self._later()

    def _start_stage(self, run_id: str, state: RunState) -> None:
        if state in (RunState.PARSING, RunState.TRIAL, RunState.FULL, RunState.DRAFTING):
            self._spawn(run_id)

    # ---------- 停、恢复、查看 ----------

    async def wait_idle(self) -> None:
        while self._job is not None and not self._job.done():
            await asyncio.gather(self._job, return_exceptions=True)
        if self._background:
            await asyncio.gather(*list(self._background), return_exceptions=True)

    async def cancel(self) -> list[tuple[str, object]]:
        """"停"：作废正在跑的导入，取消它的模型调用和后台任务。停容器、确认停掉交给 StopController。"""
        async with self._cancel_lock:
            row = self._open_run()
            stopping_run = self._runner_run
            oid = None
            if row is not None and row["state"] in ACTIVE_STATES:
                run_id = row["id"]
                with transaction(self._conn):
                    self._set_state(run_id, RunState.CANCELLED, card_id=None)
                    if row["card_id"]:
                        self._conn.execute("UPDATE cards SET status='void' WHERE id=? AND status='open'",
                                           (row["card_id"],))
                    oid = self._enqueue("import.cancelled")
                self._bg.cancel_job(f"import:{run_id}")
            if (oid is not None or row is None) and self._busy():
                self._job.cancel()
                await asyncio.gather(self._job, return_exceptions=True)
            if (self._runner is not None and stopping_run is not None and self._runner_run == stopping_run
                    and (row is None or oid is not None)):
                self._unconfirmed_runners[stopping_run] = self._runner
                self._runner, self._runner_run = None, None
            if oid is not None:
                await self._announce(oid)
                await self._changed()
            items = [(f"import:{rid}", runner.sandbox) for rid, runner in self._unconfirmed_runners.items()]
            self._unconfirmed_runners.clear()
            if oid is not None:
                log_event(log, "import.cancelled", run_id=run_id, sandboxes=len(items))
            return items

    async def resume(self) -> None:
        """启动时：parsing / trial / full / drafting 的接着做。reviewing 由 Task 23 的 resume_closing 收尾。"""
        self._check_quarantine()
        if self._busy():
            return
        row = self._open_run()
        if row is None or row["state"] not in ACTIVE_STATES:
            return
        log_event(log, "import.resumed", run_id=row["id"], state=str(row["state"]))
        self._start_stage(row["id"], row["state"])

    def mark_done(self, run_id: str) -> None:
        """ReviewService 的 on_run_done（Task 23/30）："看完了"的几步都做完了，导入改成 done，之后可以开新的。
        在调用方的事务里调；只动还在 drafting / reviewing 的那一个。推送在提交之后、后台做。"""
        with transaction(self._conn):
            changed = self._conn.execute(
                "UPDATE import_runs SET state=?, updated_at=? WHERE id=? AND state IN (?, ?)",
                (str(RunState.DONE), now_iso(), run_id, str(RunState.DRAFTING), str(RunState.REVIEWING))).rowcount
        if changed:
            log_event(log, "import.state", run_id=run_id, state=str(RunState.DONE))
            self._later()

    def status(self) -> dict | None:
        row = self._open_run()
        if row is None:
            return None
        run_id, state = row["id"], row["state"]
        params = {}
        if state is RunState.PARSING:
            total, done = self._conn.execute(
                "SELECT count(*), count(CASE WHEN status<>'pending' THEN 1 END) FROM import_files WHERE run_id=?",
                (run_id,)).fetchone()
            params = {"done": done, "total": total}
        elif state is RunState.FULL:
            total, done = self._conn.execute(
                "SELECT count(*), count(CASE WHEN status='extracted' THEN 1 END) FROM import_files "
                "WHERE run_id=? AND phase='full'", (run_id,)).fetchone()
            params = {"done": done, "total": total}
        return {"run_id": run_id, "state": str(state), "text": t(f"import.state.{state}", **params)}

    def findings(self, run_id: str) -> list[dict]:
        row = self._row(run_id)
        roots = ((row["inventory"].get("_full") or {}).get("roots") or {}) if row is not None else {}
        return [{"rel_path": display_path(r[0], roots, self._user_home), "loc": r[1], "kind": r[2]}
                for r in self._conn.execute(
                    "SELECT rel_path, loc, kind FROM secret_findings WHERE run_id=? ORDER BY id", (run_id,))]
