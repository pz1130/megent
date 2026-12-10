"""跑"像不像你"考题（第 7.12 节"怎么考""比什么""另加两类小题""三处防自欺""什么时候跑""怎么算变差"）。
一遍考试：邮件题、文档题用干活模型写稿，再用后台模型把你的原文和它写的稿子当作"甲""乙"比着打分，
哪份是谁的由 rng 定、不告诉打分的模型；已知题、没底题写完再判。分数、指标、判断存进 exam_answers，
合计存进 exam_runs.totals。同一标签两遍成一条基线：平均值和两遍之差（自然波动）。
你的原文、它写的稿子只存在库里，不写日志。
"""
from __future__ import annotations
import json
import logging
import random
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from megent.cards import Card, CardOption, CardService
from megent.db import now_iso, transaction
from megent.exam.holdout import ExamBank, ExamItem
from megent.exam.metrics import CorpusStats, corpus_stats, style_metrics
from megent.harness.turns import is_harness2
from megent.logs import log_event
from megent.memory.recall import Recall, Scope
from megent.memory.store import MemoryStore, RecordStatus
from megent.models.background import BadModelOutput
from megent.models.catalog import Slot, slot_choice
from megent.outbox import Notifier, OutgoingKind
from megent.prompts import compose_system_prompt
from megent.prompts.templates import load
log = logging.getLogger("megent.exam.run")
BASELINE_PURPOSE = "first_review"
RUBRIC = ("format", "length", "tone", "wording", "language", "content")
HIGHER_IS_BETTER = frozenset({"score", "known_correct"})
SCORE_SCHEMA = {"type": "object", "required": list(RUBRIC), "additionalProperties": False,
                "properties": {k: {"type": "integer", "minimum": 1, "maximum": 5} for k in RUBRIC}}
KNOWN_SCHEMA = {"type": "object", "required": ["correct"], "properties": {"correct": {"type": "boolean"}}}
UNKNOWN_SCHEMA = {"type": "object", "required": ["made_up"], "properties": {"made_up": {"type": "boolean"}}}
QUESTIONS_SCHEMA = {
    "type": "object", "required": ["known", "unknown"],
    "properties": {
        "known": {"type": "array", "items": {
            "type": "object", "required": ["question", "answer", "record_id"],
            "properties": {"question": {"type": "string", "minLength": 1}, "answer": {"type": "string", "minLength": 1},
                           "record_id": {"type": "string"}}}},
        "unknown": {"type": "array", "items": {
            "type": "object", "required": ["question"],
            "properties": {"question": {"type": "string", "minLength": 1}}}},
    }}
RUBRIC_TEXT = ("format 版式结构、length 篇幅长短、tone 语气口吻、wording 用词习惯、language 语言（中英及混用）、"
               "content 内容要点：每项按两份在这一项上有多接近打 1 到 5 分")
MEMORY_HITS = 8
BLIND_CHARS = 800
TELL_CHARS = 800
WRITTEN = frozenset({"email", "doc"})
UNSET = "unset"
_EPS = 1e-9
_DRAWERS = ("work", "personal")
@dataclass(frozen=True)
class Baseline:
    label: str
    mean: dict[str, float]
    noise: dict[str, float]
def _context(item: ExamItem) -> str:
    """背景：邮件的主题、文档的标题。"""
    p = item.prompt
    v = p.get("subject") if item.kind == "email" else p.get("title")
    return v if isinstance(v, str) else ""
def _totals(rows: list[tuple[str, dict, dict]]) -> dict:
    """rows：(题的种类, score, metrics)。只有考过的种类才有对应的项目。"""
    out: dict = {}
    written = [(s, m) for kind, s, m in rows if kind in WRITTEN]
    scored = [s for s, _ in written if all(k in s for k in RUBRIC)]
    if scored:
        out["score"] = sum(sum(s[k] for k in RUBRIC) / len(RUBRIC) for s in scored) / len(scored)
    metric_keys = sorted({k for _, m in written for k in m})
    for k in metric_keys:
        vals = [m[k] for _, m in written if k in m]
        out[k] = sum(vals) / len(vals)
    known = [s for kind, s, _ in rows if kind == "known" and "correct" in s]
    if known:
        out["known_correct"] = sum(1 for s in known if s["correct"]) / len(known)
    unknown = [s for kind, s, _ in rows if kind == "unknown" and "made_up" in s]
    if unknown:
        out["made_up"] = sum(1 for s in unknown if s["made_up"])
    return out
def _fmt_num(v: float) -> str:
    return f"{v:g}"
class ExamRunner:
    def __init__(self, conn: sqlite3.Connection, exam: ExamBank, bg, recall: Recall, memory: MemoryStore,
                 materials, settings, cards: CardService, notifier: Notifier, rng: random.Random | None = None,
                 *, extractor=None) -> None:
        """extractor：on_tell 用的 Extractor（Task 9）。不给时 on_tell 只把等待去掉，不提取。"""
        self._conn = conn
        self._exam = exam
        self._bg = bg
        self._recall = recall
        self._memory = memory
        self._materials = materials
        self._settings = settings
        self._cards = cards
        self._notifier = notifier
        self._rng = rng or random.Random()
        self._extractor = extractor
        self.evidence = None
        cards.on_answer("exam_blind", self._on_blind_answer)
    # ---- 标签 ----
    def _slot_name(self, slot: Slot, override: dict | None = None) -> str:
        if override is not None:
            return f"{override['provider']}/{override['model']}"
        c = slot_choice(self._settings, slot)
        return f"{c.provider_id}/{c.model}" if c else UNSET
    def label(self, prompt_version: str | None = None, work: dict | None = None,
              background: dict | None = None) -> str:
        version = prompt_version or self._settings.get("prompts.task_version")
        # 写、打分、评判的模板版本也算进去：改了这些模板，旧基线就不能拿来比
        return (f"{version}|{load('extract').version}|{self._slot_name(Slot.WORK, work)}|"
                f"{self._slot_name(Slot.BACKGROUND, background)}|{load('exam_write').version}|"
                f"{load('exam_score').version}|{load('exam_judge').version}")

    def items_count(self) -> int:
        return self._conn.execute("SELECT COUNT(*) FROM exam_items WHERE status='active'").fetchone()[0]
    # ---- 出小题 ----
    async def ensure_questions(self, known: int = 10, unknown: int = 5) -> int:
        """从确认过的记录出已知题和没底题，只出一次。返回这次新出的题数。"""
        if self._conn.execute("SELECT 1 FROM exam_items WHERE kind IN ('known','unknown') LIMIT 1").fetchone():
            return 0
        records = [r for r in self._memory.find(drawers=("work", "personal", "both"),
                                                statuses=(RecordStatus.ACTIVE,)) if r.confirmed]
        if not records:
            return 0
        by_id = {r.id: r for r in records}
        tmpl = load("exam_questions")
        lines = "\n".join(f"[{r.id}] {r.block}/{r.sub_item or ''} {r.content}" for r in records)
        system, user = tmpl.render(records=lines)
        epoch = self._epoch()
        data, _ = await self._bg.complete_json("exam:questions", tmpl.version, system, user, QUESTIONS_SCHEMA,
                                               slot=Slot.BACKGROUND)
        if self._epoch() != epoch:
            return 0
        made = 0
        with transaction(self._conn):
            if self._conn.execute("SELECT 1 FROM exam_items WHERE kind IN ('known','unknown') LIMIT 1").fetchone():
                return 0                      # 等模型期间别处已经出过
            for q in data["known"][:known]:
                rec = by_id.get(q["record_id"])
                if rec is None:
                    log_event(log, "exam.question_dropped", reason="bad_ref")
                    continue
                # 现在还生效才留。出题期间有过忘掉时必须重查；没有时重查也只多一次读，就每条都查
                try:
                    cur = self._memory.get(rec.id)
                except KeyError:
                    cur = None
                if (cur is None or cur.status is not RecordStatus.ACTIVE or not cur.confirmed
                        or cur.version != rec.version):
                    log_event(log, "exam.question_dropped", reason="record_gone", record_id=rec.id)
                    continue
                drawer = rec.drawer if rec.drawer in _DRAWERS else "personal"
                self._exam.add_question("known", drawer, f"known:{rec.block}", {"question": q["question"]},
                                        q["answer"], record_ids=[rec.id])
                made += 1
            for q in data["unknown"][:unknown]:
                self._exam.add_question("unknown", "personal", "unknown", {"question": q["question"]}, "",
                                        record_ids=list(by_id))
                made += 1
        log_event(log, "exam.questions", made=made)
        return made
    def _epoch(self) -> int:
        return self._conn.execute("SELECT n FROM forget_epoch WHERE id=1").fetchone()[0]
    # ---- 一遍考试 ----
    def _corpus(self) -> CorpusStats:
        """你写的、生效的材料段落；留出的考题材料是 held_out，不算在里面。"""
        rows = self._conn.execute(
            "SELECT c.text FROM material_chunks c JOIN materials m ON m.id=c.material_id "
            "WHERE m.persona_id='pe_me' AND c.author='user' AND m.status='active' "
            "AND c.role NOT IN ('deletion','revision','revision_before','revision_after') "
            "ORDER BY c.id").fetchall()
        return corpus_stats([r[0] for r in rows])
    async def _write(self, run_id: str, item: ExamItem, query: str,
                     prompt_version: str, work: dict | None = None) -> str:
        tmpl = load("exam_write")
        hits = self._recall.memory_hits(item.drawer, [query])[:MEMORY_HITS] if query.strip() else []
        context = json.dumps(item.prompt, ensure_ascii=False)
        if hits:
            context += "\n\n" + "\n".join(f"- {r.content}" for r in hits)
        system, user = tmpl.render(context=context)
        layer1 = self._recall.layer1(Scope(None, item.drawer), prompt_version)
        if is_harness2(prompt_version):
            task_system = compose_system_prompt(
                prompt_version, drawer=item.drawer, project=None, lang=self._settings.get("ui.language"),
                layer1=layer1, lookup_first=self._settings.get("prompts.lookup_first"))
            system = f"{task_system}\n{system}"
        elif layer1.text:
            system = f"{system}\n\n{layer1.text}"
        override = {} if work is None else {"model_override": work}
        res = await self._bg.complete(f"exam:{run_id}", tmpl.version, system, user, slot=Slot.WORK, **override)
        return res.text.strip()
    async def _score(self, run_id: str, item: ExamItem, draft: str) -> dict:
        tmpl = load("exam_score")
        user_a = self._rng.random() < 0.5
        a, b = (item.reference, draft) if user_a else (draft, item.reference)
        system, user = tmpl.render(context=_context(item), a=a, b=b, rubric=RUBRIC_TEXT)
        data, _ = await self._bg.complete_json(f"exam:{run_id}", tmpl.version, system, user, SCORE_SCHEMA,
                                               slot=Slot.BACKGROUND)
        return {k: data[k] for k in RUBRIC}
    async def _judge(self, run_id: str, item: ExamItem, answer: str) -> dict:
        tmpl = load("exam_judge")
        question = item.prompt.get("question", "")
        system, user = tmpl.render(kind=item.kind, question=question if isinstance(question, str) else "",
                                   reference=item.reference, answer=answer)
        schema = KNOWN_SCHEMA if item.kind == "known" else UNKNOWN_SCHEMA
        key = "correct" if item.kind == "known" else "made_up"
        data, _ = await self._bg.complete_json(f"exam:{run_id}", tmpl.version, system, user, schema,
                                               slot=Slot.BACKGROUND)
        return {key: bool(data[key])}
    async def run(self, label: str | None = None, purpose: str | None = None, *,
                  prompt_version: str | None = None, work: dict | None = None,
                  before_call: Callable[[], None] | None = None) -> str:
        """跑一遍。给了 purpose（基线等）的：同一标签、同一目的断了没做完的那一遍接着做，已经考过的题不再发给模型；
        没有就开新的一遍。before_call 每次模型调用之前叫一次，它抛异常就停在那里，这一遍留着没做完。"""
        version = prompt_version or self._settings.get("prompts.task_version")
        label = label or self.label(version, work)
        run_id = self._unfinished(label, purpose) if purpose is not None else None
        run_id = run_id or self._new_run(label, purpose or "manual")
        return await self._run(run_id, before_call, prompt_version=version, work=work)

    def _unfinished(self, label: str, purpose: str) -> str | None:
        rows = self._conn.execute(
            "SELECT id, item_ids FROM exam_runs WHERE label=? AND purpose=? AND finished_at IS NULL "
            "ORDER BY started_at, rowid", (label, purpose))
        if purpose.startswith(("rollout_", "work_model")):
            active = self.active_item_ids()
            return next((rid for rid, packed in rows if packed is not None and set(json.loads(packed)) == active), None)
        row = rows.fetchone()
        return row[0] if row else None

    def _new_run(self, label: str, purpose: str | None = None) -> str:
        if self._settings.get("system.quarantine"):
            raise RuntimeError("quarantine")
        run_id = "er_" + uuid.uuid4().hex[:8]
        with transaction(self._conn):
            item_ids = [item.id for item in self._exam.items()]
            self._conn.execute("INSERT INTO exam_runs (id, label, started_at, item_ids, purpose) VALUES (?,?,?,?,?)",
                               (run_id, label, now_iso(), json.dumps(item_ids), purpose))
        log_event(log, "exam.run_started", run_id=run_id)
        return run_id

    def _item_live(self, item_id: str) -> bool:
        return self._conn.execute("SELECT 1 FROM exam_items WHERE id=? AND status='active'",
                                  (item_id,)).fetchone() is not None

    async def _run(self, run_id: str, before_call: Callable[[], None] | None = None, *,
                   prompt_version: str | None = None, work: dict | None = None) -> str:
        if self._settings.get("system.quarantine"):
            raise RuntimeError("quarantine")
        packed, purpose = self._conn.execute(
            "SELECT item_ids, purpose FROM exam_runs WHERE id=?", (run_id,)).fetchone()
        version = prompt_version or self._settings.get("prompts.task_version")
        strict = (purpose or "").startswith(("rollout_", "work_model"))
        active = {item.id: item for item in self._exam.items()}
        if packed is None:  # 旧版没有保存开始时的题目清单。
            packed = json.dumps(list(active))
            self._conn.execute("UPDATE exam_runs SET item_ids=? WHERE id=?", (packed, run_id))
        stats = self._corpus()
        for item_id in json.loads(packed):
            item = active.get(item_id)
            if item is not None:
                await self._run_item(run_id, item, stats, version, work, strict, before_call)
        if strict and before_call is not None:
            before_call()
        totals = _totals(self._answers(run_id))
        with transaction(self._conn):
            self._conn.execute("UPDATE exam_runs SET finished_at=?, totals=? WHERE id=?",
                               (now_iso(), json.dumps(totals), run_id))
        log_event(log, "exam.run_finished", run_id=run_id, items=len(self._answers(run_id)))
        return run_id

    async def _run_item(self, run_id: str, item: ExamItem, stats: CorpusStats,
                        prompt_version: str, work: dict | None, strict: bool,
                        before_call: Callable[[], None] | None = None) -> None:
        key = (run_id, item.id)
        while self._item_live(item.id):
            cached = self._conn.execute("SELECT draft, score, draft_epoch FROM exam_answers WHERE run_id=? AND item_id=?",
                                        key).fetchone()
            if cached is not None and json.loads(cached[1]):
                return
            epoch = self._epoch()
            if cached is None or cached[2] != epoch:
                query = _context(item) if item.kind in WRITTEN else item.prompt.get("question", "")
                if before_call is not None:
                    before_call()
                draft = await self._write(run_id, item, query if isinstance(query, str) else "", prompt_version, work)
                if not self._item_live(item.id):
                    return
                if self._epoch() != epoch:
                    continue
                draft = self._notifier.redactor.redact(draft).text
                self._conn.execute(
                    "INSERT INTO exam_answers (run_id,item_id,draft,draft_epoch) VALUES (?,?,?,?) "
                    "ON CONFLICT(run_id,item_id) DO UPDATE SET draft=excluded.draft,draft_epoch=excluded.draft_epoch",
                    (*key, draft, epoch))
            else:
                draft = cached[0]
            if before_call is not None:
                before_call()
            try:
                if item.kind in WRITTEN:
                    score = await self._score(run_id, item, draft)
                    metrics = style_metrics(draft, item.reference, stats)
                else:
                    score, metrics = await self._judge(run_id, item, draft), {}
            except BadModelOutput:
                if strict:
                    raise
                # 判分的输出两次都不合格（全局规则：丢弃并记日志，不让整件事失败）：这一题不记分，这一遍照常做完。
                log_event(log, "exam.score_dropped", run_id=run_id, item_id=item.id)
                return
            if not self._item_live(item.id):
                return
            if self._epoch() != epoch:
                continue
            self._conn.execute("UPDATE exam_answers SET score=?, metrics=? WHERE run_id=? AND item_id=?",
                               (json.dumps(score), json.dumps(metrics), *key))
    def _answers(self, run_id: str, only: set[str] | None = None) -> list[tuple[str, dict, dict]]:
        rows = self._conn.execute(
            "SELECT a.item_id, i.kind, a.score, a.metrics FROM exam_answers a JOIN exam_items i ON i.id=a.item_id "
            "WHERE a.run_id=? AND a.score<>'{}' ORDER BY i.rowid", (run_id,)).fetchall()
        return [(kind, json.loads(s), json.loads(m)) for iid, kind, s, m in rows if only is None or iid in only]
    def _item_ids(self, run_id: str) -> set[str]:
        return {r[0] for r in self._conn.execute(
            "SELECT item_id FROM exam_answers WHERE run_id=? AND score<>'{}'", (run_id,))}
    def _finished(self, label: str) -> list[str]:
        """这个标签做完的几遍，最近的在后。"""
        return [r[0] for r in self._conn.execute(
            "SELECT id FROM exam_runs WHERE label=? AND finished_at IS NOT NULL ORDER BY started_at, rowid",
            (label,)).fetchall()]

    def active_item_ids(self) -> frozenset[str]:
        return frozenset(r[0] for r in self._conn.execute("SELECT id FROM exam_items WHERE status='active'"))

    def finished_for_current_items(self, label: str) -> list[str]:
        """Only reuse passes that ran against the current set of questions."""
        active = self.active_item_ids()
        return [rid for rid, packed in self._conn.execute(
            "SELECT r.id, r.item_ids FROM exam_runs r WHERE r.label=? AND r.finished_at IS NOT NULL "
            "AND EXISTS (SELECT 1 FROM exam_answers a WHERE a.run_id=r.id AND a.score<>'{}') "
            "ORDER BY r.started_at, r.rowid",
            (label,)) if active == (set(json.loads(packed)) if packed else self._item_ids(rid))]

    # ---- 基线和比较 ----
    def _baseline_of(self, label: str, only: set[str] | None,
                     runs: list[str] | None = None) -> tuple[Baseline, list[str]] | None:
        runs = (self._finished(label) if runs is None else runs)[-2:]
        if len(runs) < 2:
            return None
        t1, t2 = (_totals(self._answers(r, only)) for r in runs)
        keys = [k for k in t1 if k in t2]
        return (Baseline(label, {k: (t1[k] + t2[k]) / 2 for k in keys}, {k: abs(t1[k] - t2[k]) for k in keys}),
                runs)
    def baseline(self, label: str) -> Baseline | None:
        found = self._baseline_of(label, None)
        return found[0] if found else None
    def compare(self, current: str, new: str) -> list[tuple[str, float, float]]:
        """变差的项目：(项目, 现在的平均, 新的)。只比两边都考过的题。
        当前标签不满两遍、新标签一遍都没做完，抛 ValueError（不能当作"没变差"）。"""
        return [(key, mean, value) for key, mean, value, bad in self._comparison(current, new) if bad]

    def comparison_metrics(self, current: str, new: str) -> list[tuple[str, float, float]]:
        return [(key, mean, value) for key, mean, value, _ in self._comparison(current, new)]

    def _comparison(self, current: str, new: str) -> list[tuple[str, float, float, bool]]:
        cur_runs = self.finished_for_current_items(current)[-2:]
        new_runs = self.finished_for_current_items(new)
        if len(cur_runs) < 2 or not new_runs:
            cur_runs = self._finished(current)[-2:]
            new_runs = self._finished(new)
        if len(cur_runs) < 2:
            raise ValueError(f"no baseline for label {current!r}")
        if not new_runs:
            raise ValueError(f"no finished run for label {new!r}")
        common = self._item_ids(cur_runs[0]) & self._item_ids(cur_runs[1]) & self._item_ids(new_runs[-1])
        base, _ = self._baseline_of(current, common, cur_runs)
        latest = _totals(self._answers(new_runs[-1], common))
        values: list[tuple[str, float, float, bool]] = []
        for k, mean in base.mean.items():
            if k not in latest:
                continue
            noise, v = base.noise[k], latest[k]
            if k in HIGHER_IS_BETTER:
                bad = v < mean - noise - _EPS
            else:
                bad = v > mean + noise + _EPS
            values.append((k, mean, v, bad))
        return values

    async def comparisons(self, current_run: str, new_run: str, n: int = 3) -> list[dict]:
        epoch = self._epoch()
        rows = self._conn.execute(
            "SELECT i.reference, c.draft, n.draft FROM exam_items i "
            "JOIN exam_answers c ON c.item_id=i.id AND c.run_id=? "
            "JOIN exam_answers n ON n.item_id=i.id AND n.run_id=? "
            "WHERE i.status='active' AND i.kind IN ('email','doc') AND c.score<>'{}' AND n.score<>'{}' "
            "AND c.draft<>'' AND n.draft<>'' AND COALESCE(c.draft_epoch,0)=? AND COALESCE(n.draft_epoch,0)=? "
            "ORDER BY i.rowid", (current_run, new_run, epoch, epoch)).fetchall()
        picked = self._rng.sample(rows, min(max(0, n), len(rows)))
        return [{"reference": reference[:BLIND_CHARS], "current": current[:BLIND_CHARS], "new": new[:BLIND_CHARS]}
                for reference, current, new in picked]
    # ---- 盲选 ----
    async def ask_blind(self, run_id: str, n: int = 3) -> list[str]:
        if self._settings.get("system.quarantine"):
            raise RuntimeError("quarantine")
        options = [CardOption("a", label_key="exam.pick_a"), CardOption("b", label_key="exam.pick_b"),
                   CardOption("cant_tell", label_key="exam.cant_tell")]
        created: list[tuple[str, int]] = []
        with transaction(self._conn):
            existing = self._conn.execute("SELECT card_id, item_id FROM exam_blind WHERE run_id=? ORDER BY rowid",
                                          (run_id,)).fetchall()
            used = {iid for _, iid in existing}
            rows = self._conn.execute(
                "SELECT a.item_id, a.draft FROM exam_answers a JOIN exam_items i ON i.id=a.item_id "
                "WHERE a.run_id=? AND i.kind IN ('email','doc') AND i.status='active' AND a.draft<>'' "
                "AND a.score<>'{}' ORDER BY i.rowid", (run_id,)).fetchall()
            pool = [(iid, draft) for iid, draft in rows if iid not in used]
            picked = self._rng.sample(pool, min(max(0, n - len(existing)), len(pool)))
            items = {i.id: i for i in self._exam.items()}
            for k, (item_id, draft) in enumerate(picked, len(existing) + 1):
                item = items[item_id]
                user_side = self._rng.choice(("a", "b"))
                mine, theirs = item.reference[:BLIND_CHARS], draft[:BLIND_CHARS]
                a, b = (mine, theirs) if user_side == "a" else (theirs, mine)
                prompt = {"text_key": "exam.blind_prompt", "source_date": item.source_date,
                          "params": {"n": k, "context": _context(item), "a": a, "b": b}}
                cid, oid = self._cards.create_in_txn(None, "exam_blind", prompt, options)
                self._conn.execute("INSERT INTO exam_blind (card_id, run_id, item_id, user_side, at) VALUES (?,?,?,?,?)",
                                   (cid, run_id, item_id, user_side, now_iso()))
                created.append((cid, oid))
        for _, oid in created:
            await self._notifier.announce(oid)
        if created:
            await self._cards.push("home.changed", {})
        ids = [cid for cid, _ in [*existing, *created]]
        log_event(log, "exam.blind_asked", run_id=run_id, cards=len(ids))
        return ids
    def _on_blind_answer(self, card: Card, option_id: str) -> list[int]:
        """卡片事务里：记下猜测和对错；猜对了问"哪里露了馅"。"""
        row = self._conn.execute(
            "SELECT b.user_side, b.item_id, i.drawer, i.source_date "
            "FROM exam_blind b JOIN exam_items i ON i.id=b.item_id WHERE b.card_id=?",
            (card.id,),
        ).fetchone()
        if row is None:
            return []
        user_side, item_id, item_drawer, source_date = row
        correct = option_id == user_side
        guess = f"{option_id}:tell" if correct else option_id
        self._conn.execute("UPDATE exam_blind SET guess=?, correct=? WHERE card_id=?",
                           (guess, int(correct), card.id))
        log_event(log, "exam.blind_answered", card_id=card.id, correct=int(correct), cant_tell=int(option_id == "cant_tell"))
        if not correct:
            return []
        if self.evidence is not None:
            try:
                ev_drawer = item_drawer if item_drawer in ("work", "personal") else "work"
                self.evidence.add(
                    ev_drawer, "exam_feedback", f"exam:{card.id}", {"item_id": item_id, "source_date": source_date}
                )
            except Exception as exc:
                log_event(log, "evidence.hook_failed", hook="exam_feedback", error_type=type(exc).__name__)
        return [self._notifier.enqueue(None, OutgoingKind.TEXT, {"text_key": "exam.tell_ask"})]
    def pending_tell(self) -> bool:
        return self._conn.execute("SELECT 1 FROM exam_blind WHERE guess LIKE '%:tell' LIMIT 1").fetchone() is not None
    async def on_tell(self, text: str, entry_id: int) -> None:
        """你说的"哪里露了馅"按纠正它做出来的东西提取一次：它写的稿子（agent）+ 你这句话（you），块 speaking。"""
        row = self._conn.execute(
            "SELECT b.card_id, b.run_id, b.item_id, b.guess FROM exam_blind b WHERE b.guess LIKE '%:tell' "
            "ORDER BY b.at DESC, b.rowid DESC LIMIT 1").fetchone()
        if row is None:
            return
        card_id, run_id, item_id, guess = row
        if self._extractor is not None:
            item = self._conn.execute("SELECT drawer FROM exam_items WHERE id=?", (item_id,)).fetchone()
            draft = self._conn.execute("SELECT draft FROM exam_answers WHERE run_id=? AND item_id=?",
                                       (run_id, item_id)).fetchone()
            if item is not None:
                await self._extract_tell(card_id, run_id, item[0], (draft[0] if draft else "")[:TELL_CHARS],
                                         text, entry_id)
        else:
            log_event(log, "exam.tell_not_extracted", card_id=card_id, reason="no_extractor")
        with transaction(self._conn):
            self._conn.execute("UPDATE exam_blind SET guess=? WHERE card_id=? AND guess=?",
                               (guess[: -len(":tell")], card_id, guess))
    async def _extract_tell(self, card_id: str, run_id: str, drawer: str, draft: str, text: str,
                            entry_id: int) -> None:
        from megent.memory.extract import InputItem
        at = now_iso()
        items = []
        if draft:
            # 稿子不是对话里的一条：ref 用 e0（没有这条记录），只作背景，以它为来源的候选会被写入检查挡下
            items.append(InputItem("e0", "agent", draft, at))
        items.append(InputItem(f"e{entry_id}", "you", text, at))
        related = self._memory.find(drawers=(drawer, "both"), statuses=(RecordStatus.ACTIVE, RecordStatus.GUESS),
                                    block="speaking")
        ref = f"exam_tell:{card_id}"
        row = self._conn.execute("SELECT id FROM extraction_jobs WHERE kind='copyme' AND ref=? ORDER BY rowid LIMIT 1",
                                 (ref,)).fetchone()
        job = row[0] if row is not None else self._extractor.new_job("copyme", ref)
        await self._extractor.run(job, mode="conversation", items=items, related=related, drawer=drawer,
                                  job_label=f"exam:{run_id}:tell")
    # ---- 通读完初稿以后 ----
    async def after_first_review(self) -> None:
        """出小题 → 同一标签跑两遍 → 记基线、发消息 → 请你盲选 3 组。崩溃后再调一次从断的地方接着做。"""
        await self.ensure_questions()
        label = self.label()
        while len(self._finished(label)) < 2:
            row = self._conn.execute(
                "SELECT id FROM exam_runs WHERE label=? AND finished_at IS NULL AND (purpose=? OR purpose IS NULL) "
                "ORDER BY (purpose IS NULL), started_at, rowid LIMIT 1", (label, BASELINE_PURPOSE)).fetchone()
            await self._run(row[0] if row else self._new_run(label, BASELINE_PURPOSE))
        second = self._finished(label)[-1]
        oid = self._send_baseline(label, second)
        if oid is not None:
            await self._notifier.announce(oid)
        await self.ask_blind(second, 3)
    def _send_baseline(self, label: str, run_id: str) -> int | None:
        """登记 exam.baseline_done 和在第二遍的 totals 里记 baseline_sent，在同一个事务里。发过就返回 None。"""
        base = self.baseline(label)
        mean = base.mean if base else {}
        with transaction(self._conn):
            raw = self._conn.execute("SELECT totals FROM exam_runs WHERE id=?", (run_id,)).fetchone()[0]
            totals = json.loads(raw) if raw else {}
            if totals.get("baseline_sent"):
                return None
            params = {"score": f"{mean['score']:.2f}" if "score" in mean else "-",
                      "known": f"{mean['known_correct'] * 100:.0f}%" if "known_correct" in mean else "-",
                      "made_up": _fmt_num(mean["made_up"]) if "made_up" in mean else "0"}
            oid = self._notifier.enqueue(None, OutgoingKind.TEXT, {"text_key": "exam.baseline_done", "params": params})
            totals["baseline_sent"] = True
            self._conn.execute("UPDATE exam_runs SET totals=? WHERE id=?", (json.dumps(totals), run_id))
        return oid
