"""提取 II（第 8.6、8.9 节）：和已有记忆的关系、原则的三道关、说的和做的。

把 Extractor 核对过的候选放进记忆：判重并补来源/确认、取代、分场合、标争议，原则过三道关，
自我描述核对"说的和做的"。拿不准的进待问清单。所有写入走 MemoryStore 的写入路径，
请求编号用 job_id:n:step，崩溃重跑不会重复写。
"""
from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from difflib import SequenceMatcher

from megent.db import now_iso, transaction
from megent.logs import log_event
from megent.memory.asklist import AskList
from megent.memory.blocks import SELF_CHECK_BLOCKS
from megent.memory.extract import Verified
from megent.memory.store import (SEARCHABLE, Draft, MemoryStore, Record, RecordStatus, SourceRole, VersionConflict,
                                 WriteRejected)
from megent.personas import DEFAULT_PERSONA
from megent.prompts.templates import load

SIMILAR = 0.9
COUNTER_MIN = 3
_PUNCT = re.compile(r"[\s\W]+", re.UNICODE)

PLATITUDES = ("做事严谨", "注重质量", "认真负责", "追求卓越", "注重细节", "精益求精", "积极主动", "团队合作",
              "结果导向", "以客户为中心", "务实高效", "严谨细致", "高标准严要求",
              "attention to detail", "high quality", "be rigorous", "customer first", "results-oriented",
              "team player", "proactive")


def near_same(a: str, b: str) -> bool:
    aa = _PUNCT.sub("", a)
    bb = _PUNCT.sub("", b)
    return SequenceMatcher(None, aa, bb).ratio() >= SIMILAR


@dataclass(frozen=True)
class Placed:
    kind: str            # created / source_added / confirmed / superseded / disputed / context / dropped / duplicate
    record_id: str | None = None
    ask_id: str | None = None
    reason: str | None = None


class Relator:
    def __init__(self, conn: sqlite3.Connection, memory: MemoryStore, materials, bg, asklist: AskList,
                 similar: Callable[[str, str], list[Record]]) -> None:
        self._conn = conn
        self._memory = memory
        self._materials = materials
        self._bg = bg
        self._ask = asklist
        self._similar = similar
        self.evidence = None

    async def place(self, job_id: str, v: Verified, ask_guesses: bool) -> Placed:
        rk = lambda step: f"{job_id}:{v.n}:{step}"
        draft = v.draft
        relation, related_id = v.relation, v.related_id
        # 1. 原则三道关
        if draft.tag == "principle":
            draft, dropped = self._principle_gates(draft, v.principle)
            if dropped:
                return Placed("dropped", reason="gates")
        try:
            if relation == "new":
                previous = self._memory.request_result(rk("new"))
                if previous is not None:
                    return self._replay_new(previous.record_id, draft.drawer)
                source_write = self._memory.request_result(rk("source"))
                related_id = source_write.record_id if source_write is not None else self._nearby_record(draft)
                if related_id is None:
                    return await self._do_new(rk, draft, v, ask_guesses)
                if not self._is_own(draft):
                    return Placed("dropped", reason="dup_recheck")
                relation = "duplicate"
            with transaction(self._conn):
                previous = self._memory.request_result(rk("new"))
                if previous is not None:
                    record = self._memory.get(previous.record_id)
                    if record.status not in SEARCHABLE or record.drawer != draft.drawer:
                        return Placed("dropped", reason="bad_ref")
                    if relation == "update" and self._memory.request_result(rk("sup")) is not None:
                        return Placed("superseded", record_id=record.id)
                    if record.status is RecordStatus.DISPUTED:
                        return Placed("disputed", record.id, self._ask.latest_for_record(record.id, "disputed"))
                target = self._check_target(draft, related_id)
                if target is None:
                    return Placed("dropped", reason="bad_ref")
                return self._dispatch(rk, draft, v, relation, target)
        except VersionConflict:
            return Placed("dropped", reason="bad_ref")
        except KeyError:
            return Placed("dropped", reason="bad_ref")
        except WriteRejected as e:
            return Placed("dropped", reason=e.reason)

    # ---- 原则三道关 ----

    def _principle_gates(self, draft: Draft, principle: dict | None) -> tuple[Draft, bool]:
        principle = principle or {}
        # 第 3 关：不是空话
        content_low = draft.content.lower()
        gate3 = (not principle.get("platitude", False)
                 and not any(p.lower() in content_low for p in PLATITUDES))
        if not gate3:
            return draft, True
        # 第 1 关：不同场合 >= 2
        occasions = self._distinct_occasions(draft)
        gate1 = occasions >= 2
        # 第 2 关：new_case 和 case_action 都在，且 new_case 不是任何 quote 的子串
        new_case = (principle.get("new_case") or "").strip()
        case_action = (principle.get("case_action") or "").strip()
        gate2 = bool(new_case) and bool(case_action) and not any(new_case in q for q in draft.quotes)
        if gate1 and gate2 and (draft.not_applicable or "").strip():
            # 保持 principle；原则是推出来的，一律当"猜的"，等你在复制我里确认
            return replace(draft, status=RecordStatus.GUESS, confirmed=False), False
        if gate1 or gate2:
            # 降级成限定场合的偏好
            ctx = draft.context or (principle.get("occasions") or [None])[0]
            return replace(draft, tag=None, context=ctx), False
        return draft, True

    def _distinct_occasions(self, draft: Draft) -> int:
        seen = set()
        for s in draft.sources:
            if s.kind == "material":
                seen.add(("m", s.material_id))
            else:
                r = self._conn.execute("SELECT session_id FROM entries WHERE id=?",
                                       (s.entry_id,)).fetchone()
                seen.add(("s", r[0] if r else s.entry_id))
        return len(seen)

    def _nearby_record(self, draft: Draft) -> str | None:
        try:
            candidates = self._similar(draft.drawer, draft.content, persona=draft.persona_id)
        except TypeError:
            candidates = self._similar(draft.drawer, draft.content)
        return next((candidate.id for candidate in candidates
                     if candidate.status in SEARCHABLE and candidate.drawer == draft.drawer
                     and candidate.persona_id == draft.persona_id
                     and near_same(draft.content, candidate.content)), None)

    def _check_target(self, draft: Draft, related_id: str | None) -> Record | None:
        if related_id is None:
            return None
        try:
            rec = self._memory.get(related_id)
        except KeyError:
            return None
        if rec.status in SEARCHABLE and rec.drawer == draft.drawer and rec.persona_id == draft.persona_id:
            return rec


    def _dispatch(self, rk, draft: Draft, v: Verified, relation: str, target: Record) -> Placed:
        if relation == "duplicate":
            return self._do_duplicate(rk, draft, target)
        if relation == "update":
            return self._do_update(rk, draft, target.id)
        if relation == "context" and draft.context:
            new = self._memory.create(rk("new"), draft)
            if not target.context and v.context_old:
                self._memory.update(rk("context"), target.id, target.version, {"context": v.context_old})
            return Placed("context", record_id=new.record_id)
        return self._do_conflict(rk, draft, target.id)

    def _is_own(self, draft: Draft) -> bool:
        return any(s.role in (SourceRole.USER, SourceRole.AGENT_CONFIRMED) for s in draft.sources)

    def _do_duplicate(self, rk, draft: Draft, rec: Record) -> Placed:
        if not self._is_own(draft):
            return Placed("dropped", reason="duplicate")
        related_id = rec.id
        if self._memory.request_result(rk("confirm")) is not None:
            return Placed("confirmed", record_id=related_id)
        index = next(i for i, src in enumerate(draft.sources)
                     if src.role in (SourceRole.USER, SourceRole.AGENT_CONFIRMED))
        quote = draft.quotes[index] if index < len(draft.quotes) else None
        res = self._memory.add_source(rk("source"), related_id, rec.version, draft.sources[index], quote)
        if res.duplicate_request or rec.status is RecordStatus.DISPUTED:
            return Placed("source_added", record_id=related_id)
        if rec.status is RecordStatus.GUESS or (rec.status is RecordStatus.ACTIVE and not rec.confirmed
                                               and not any(s.role in (SourceRole.USER, SourceRole.AGENT_CONFIRMED)
                                                           for s in rec.sources)):
            confirmed = self._memory.update(rk("confirm"), related_id, res.version, {"confirmed": True})
            if rec.status is RecordStatus.GUESS:
                self._memory.set_status(rk("status"), related_id, confirmed.version, RecordStatus.ACTIVE,
                                        "confirmed by you")
            self._ask.answer_guesses(related_id)
            return Placed("confirmed", record_id=related_id)
        return Placed("source_added", record_id=related_id)

    def _do_update(self, rk, draft: Draft, related_id: str) -> Placed:
        if self._is_own(draft):
            if draft.tag == "principle" and draft.status is RecordStatus.GUESS:
                return self._do_conflict(rk, draft, related_id)
            new = self._memory.create(rk("new"), replace(draft, supersedes=related_id, status=RecordStatus.ACTIVE))
            old = self._memory.get(related_id)
            self._memory.update(rk("validto"), related_id, old.version, {"valid_to": now_iso()[:10]})
            old = self._memory.get(related_id)
            self._memory.set_status(rk("sup"), related_id, old.version, RecordStatus.SUPERSEDED, "superseded")
            return Placed("superseded", record_id=new.record_id)
        new = self._memory.create(rk("new"), replace(draft, status=RecordStatus.DISPUTED))
        ask = self._ask.add(block=draft.block, drawer=draft.drawer, origin="disputed",
                            seed=f"旧说法 vs 新说法：{self._memory.get(related_id).content} / {draft.content}",
                            sub_item=draft.sub_item, record_id=new.record_id, related_ids=[related_id],
                            persona=draft.persona_id)
        return Placed("disputed", record_id=new.record_id, ask_id=ask)

    def _do_conflict(self, rk, draft: Draft, related_id: str) -> Placed:
        new = self._memory.create(rk("new"), replace(draft, status=RecordStatus.DISPUTED))
        ask = self._ask.add(block=draft.block, drawer=draft.drawer, origin="disputed",
                            seed="这两种做法分别什么时候用？", sub_item=draft.sub_item,
                            record_id=new.record_id, related_ids=[related_id],
                            persona=draft.persona_id)
        return Placed("disputed", record_id=new.record_id, ask_id=ask)

    async def _do_new(self, rk, draft: Draft, v: Verified, ask_guesses: bool) -> Placed:
        # 4. 说的和做的
        if (v.self_description and draft.block in SELF_CHECK_BLOCKS
                and any(s.role is SourceRole.USER for s in draft.sources)):
            disputed = await self._said_vs_did(rk, draft)
            if disputed is not None:
                return disputed
        with transaction(self._conn):
            new = self._memory.create(rk("new"), draft)
            if not new.created:
                return self._replay_new(new.record_id, draft.drawer)
            ask = None
            if draft.status is RecordStatus.GUESS and ask_guesses:
                seed = (f"我猜这是一条原则：{draft.content}" if draft.tag == "principle"
                        else f"我猜：{draft.content}")
                ask = self._ask.add(block=draft.block, drawer=draft.drawer, origin="guess", seed=seed,
                                   sub_item=draft.sub_item, record_id=new.record_id, persona=draft.persona_id)
            return Placed("created", record_id=new.record_id, ask_id=ask)

    def _replay_new(self, record_id: str, drawer: str) -> Placed:
        record = self._memory.get(record_id)
        if record.status not in SEARCHABLE or record.drawer != drawer:
            return Placed("dropped", reason="bad_ref")
        origin = "said_vs_did" if record.status is RecordStatus.DISPUTED else "guess"
        ask_id = self._ask.latest_for_record(record_id, origin)
        return Placed("disputed" if origin == "said_vs_did" else "created", record_id, ask_id)

    async def _said_vs_did(self, rk, draft: Draft) -> Placed | None:
        hits = self._materials.search([draft.content, *draft.terms], draft.drawer, limit=20, persona=draft.persona_id)
        evidence = [h for h in hits if h.author == "user"]
        if not evidence:
            return None
        ev_refs = {f"c{h.chunk_id}": h for h in evidence}
        tmpl = load("said_vs_did")
        ev_text = "\n".join(f"[c{h.chunk_id}] {h.text}" for h in evidence)
        system, user = tmpl.render(description=draft.content, evidence=ev_text)
        data, _res = await self._bg.complete_json(f"relate:{rk('svd')}", tmpl.version, system, user,
                                                  _COUNTER_SCHEMA)
        with transaction(self._conn):
            counter = {}
            for example in data["counter"]:
                ref = example["ref"]
                hit = ev_refs.get(ref)
                if hit is not None and self._materials.is_live(hit.material_id, hit.chunk_id):
                    counter.setdefault(ref, hit)
            if len(counter) < COUNTER_MIN:
                return None
            new = self._memory.create(rk("new"), replace(draft, status=RecordStatus.DISPUTED))
            if not new.created:
                return self._replay_new(new.record_id, draft.drawer)
            snippets = "；".join(hit.text for hit in counter.values())
            ask = self._ask.add(block=draft.block, drawer=draft.drawer, origin="said_vs_did",
                                seed=f"说的和做的对不上：{draft.content}；反例：{snippets}", sub_item=draft.sub_item,
                                record_id=new.record_id, related_ids=counter, persona=draft.persona_id)
            if self.evidence is not None and draft.persona_id == DEFAULT_PERSONA:
                try:
                    ev_drawer = draft.drawer if draft.drawer in ("work", "personal") else "personal"
                    self.evidence.add(
                        ev_drawer, "said_vs_did", f"record:{new.record_id}", {"said": draft.content, "did": snippets}
                    )
                except Exception as exc:
                    log_event(logging.getLogger("megent.memory.relate"), "evidence.hook_failed", hook="said_vs_did",
                              error_type=type(exc).__name__)
            return Placed("disputed", record_id=new.record_id, ask_id=ask)


_COUNTER_SCHEMA = {"type": "object", "required": ["counter"], "properties": {
    "counter": {"type": "array", "items": {"type": "object", "required": ["ref", "why"],
                                           "properties": {"ref": {"type": "string"},
                                                          "why": {"type": "string"}}}}}}
