"""提取（第 8.6 节）：把对话或材料整理成记忆候选，逐条过程序检查，合格的进记忆，其余记提取日志。

模型输出一律当不可信：先按 Schema 校验，再核对引用编号、原文、来源角色、历史文字、授权/私事、
"别再学回来"标记。崩溃重跑用 extraction_jobs.raw 复用上次输出（不重复花钱）；等模型期间有过忘掉
（forget_epoch 变了）就不存 raw。
"""
from __future__ import annotations

import json
import re
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

import jsonschema

from megent.db import now_iso, transaction
from megent.memory.blocks import BLOCKS, OTHER_MATERIAL_BLOCKS
from megent.memory.checks import PERMISSION_PHRASES, PRIVATE_WORDS, WriteChecks
from megent.memory.store import (Draft, MemoryStore, Record, RecordStatus, RecordType, SourceRef,
                                 SourceRole, WriteRejected)
from megent.personas import DEFAULT_PERSONA, who_label
from megent.prompts.templates import load

if TYPE_CHECKING:
    from megent.memory.relate import Placed

_SOURCE = {"type": "object", "required": ["ref", "quote"], "additionalProperties": False,
           "properties": {"ref": {"type": "string", "pattern": "^[ec][0-9]+$"},
                          "quote": {"type": "string", "minLength": 1, "maxLength": 400}}}
CANDIDATE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["type", "content", "block", "drawer", "sources", "relation"],
    "properties": {
        "type": {"enum": ["fact", "preference", "decision"]},
        "tag": {"enum": [None, "principle", "tension"]},
        "content": {"type": "string", "minLength": 1, "maxLength": 300},
        "block": {"enum": list(BLOCKS)},
        "sub_item": {"type": ["string", "null"]},
        "drawer": {"enum": ["work", "personal", "both"]},
        "project": {"type": ["string", "null"], "maxLength": 80},
        "context": {"type": ["string", "null"], "maxLength": 200},
        "not_applicable": {"type": ["string", "null"], "maxLength": 200},
        "terms": {"type": "array", "items": {"type": "string", "maxLength": 60}, "maxItems": 12},
        "valid_from": {"type": ["string", "null"], "pattern": "^\\d{4}-\\d{2}-\\d{2}"},
        "valid_to": {"type": ["string", "null"], "pattern": "^\\d{4}-\\d{2}-\\d{2}"},
        "sources": {"type": "array", "items": _SOURCE, "minItems": 1, "maxItems": 6},
        "confirm_ref": {"type": ["string", "null"], "pattern": "^e[0-9]+$"},
        "inferred": {"type": "boolean"},
        "self_description": {"type": "boolean"},
        "relation": {"type": "object", "required": ["kind"], "additionalProperties": False,
                     "properties": {"kind": {"enum": ["new", "duplicate", "update", "context", "conflict"]},
                                    "record_id": {"type": ["string", "null"]},
                                    "context_old": {"type": ["string", "null"], "maxLength": 200}}},
        "principle": {"type": ["object", "null"], "additionalProperties": False,
                      "properties": {"occasions": {"type": "array", "items": {"type": "string"}},
                                     "new_case": {"type": "string"}, "case_action": {"type": "string"},
                                     "platitude": {"type": "boolean"}}},
    },
}
EXTRACT_SCHEMA = {
    "type": "object", "required": ["candidates", "skipped"], "additionalProperties": False,
    "properties": {
        "candidates": {"type": "array", "maxItems": 60},
        "skipped": {"type": "array", "maxItems": 200, "items": {
            "type": "object", "required": ["ref", "reason"],
            "properties": {"ref": {"type": "string"},
                           "reason": {"enum": ["one_off", "not_confirmed", "duplicate", "not_allowed"]}}}},
    },
}

_OPTION_RE = re.compile(r"方案[一二三四1-4]|选项[一二三四1-4]|^\s*[1-4][.、)]|\b[AB][.、)]", re.MULTILINE)
_AFFIRMATIVE = re.compile(
    r"^(?:(?:好(?:的)?|可以|对(?:的)?|是的|同意|没问题|确认|采纳|赞成|"
    r"yes|agreed|i agree|approved|sounds good)(?=$|[\s，。！、,.!；;：:]|这个|这样|按|就)|就按|就用)",
    re.IGNORECASE)
_QUALIFIED = re.compile(
    r"[？?]|不同意|不赞成|不采纳|不可以|不行|反对|拒绝|但是|不过|前提是|"
    r"(?:^|[，。；,;\s])不[，。；,;\s]|\b(?:no|not|disagree|but|unless|except|however)\b", re.IGNORECASE)
_ASSENT_PREFIX = re.compile(r"^[\s，。！、,.!；;：:]*(?:那就|就按|就用|就|请按|按|用)?")
_ASSENT_FILLERS = {"这个", "这个建议", "这样", "这样做", "你的建议", "你说的做", "this", "that", "do that"}


@dataclass(frozen=True)
class InputItem:
    ref: str
    who: str                  # "you" | "agent" | "user_material" | "other_material"
    text: str
    at: str
    label: str = ""


@dataclass(frozen=True)
class Verified:
    n: int
    draft: Draft
    relation: str
    related_id: str | None
    self_description: bool
    principle: dict | None
    ref: str
    context_old: str | None = None


@dataclass
class ExtractOutcome:
    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    disputed: list[str] = field(default_factory=list)
    asked: list[str] = field(default_factory=list)
    rejected: list[tuple[str, str]] = field(default_factory=list)
    permission_hint: bool = False
    raw_reused: bool = False


Placer = Callable[[str, Verified, bool], Awaitable["Placed"]]


def items_from_entries(entries) -> list[InputItem]:
    out: list[InputItem] = []
    for e in entries:
        if getattr(e, "deleted", False):
            continue
        kind = str(e.kind)
        if kind == "user_message":
            out.append(InputItem(f"e{e.id}", "you", e.content.get("text", ""), e.created_at))
        elif kind == "model_text":
            out.append(InputItem(f"e{e.id}", "agent", e.content.get("text", ""), e.created_at))
    return out


def items_from_chunks(material, chunks) -> list[InputItem]:
    out: list[InputItem] = []
    for c in chunks:
        who = "user_material" if c.author == "user" else "other_material"
        label = f"{material.rel_path} · {c.loc}"
        if c.role == "deletion":
            label += " · 已删去的文字"
        elif c.role in ("revision", "revision_before", "revision_after"):
            label += " · 版本改动"
        if material.status == "replaced":
            label += " · 旧版本"
        at = material.meta.get("date", "") if isinstance(material.meta, dict) else ""
        out.append(InputItem(f"c{c.id}", who, c.text, at, label))
    return out


def new_job_id() -> str:
    return "x_" + uuid.uuid4().hex[:12]


class Extractor:
    def __init__(self, conn, memory: MemoryStore, materials, bg, checks: WriteChecks,
                 names: Callable[[], list[str]], place: Placer | None = None) -> None:
        self._conn = conn
        self._memory = memory
        self._materials = materials
        self._bg = bg
        self._checks = checks
        self._names = names
        self._place = place

    def new_job(self, kind: str, ref: str) -> str:
        jid = new_job_id()
        with transaction(self._conn):
            self._conn.execute(
                "INSERT INTO extraction_jobs (id, kind, ref, state, created_at) VALUES (?,?,?,?,?)",
                (jid, kind, ref, "pending", now_iso()))
        return jid

    def _job_state(self, job_id: str) -> tuple[str, str | None]:
        r = self._conn.execute("SELECT state, raw FROM extraction_jobs WHERE id=?", (job_id,)).fetchone()
        return (r[0], r[1]) if r else ("pending", None)

    def _epoch(self) -> int:
        return self._conn.execute("SELECT n FROM forget_epoch WHERE id=1").fetchone()[0]

    def needs_model(self, job_id: str) -> bool:
        state, raw = self._job_state(job_id)
        return state != "done" and raw is None

    async def run(self, job_id: str, *, mode: str, items: list[InputItem], related: list[Record],
                  drawer: str, choose_drawer: bool = False, ask_guesses: bool = True,
                  force_new: bool = False, defer_finish: bool = False,
                  job_label: str | None = None, persona: str = DEFAULT_PERSONA,
                  names: Sequence[str] | None = None) -> ExtractOutcome:
        """job_label：模型调用记账用的 job 名（导入用 "import:<编号>:<阶段>"，Task 21）；不给就是 extract:<种类>:<引用>。"""
        out = ExtractOutcome()
        state, raw = self._job_state(job_id)
        if state == "done":
            return out
        if defer_finish:
            row = self._conn.execute("SELECT result FROM extraction_jobs WHERE id=?", (job_id,)).fetchone()
            if row and row[0] is not None:
                return ExtractOutcome(**json.loads(row[0]))
        related = [record for record in related if record.persona_id == persona]
        if not choose_drawer:
            related = [record for record in related if record.drawer in (drawer, "both")]
        # 1. 拿模型输出
        if raw is not None:
            saved = json.loads(raw)
            data = saved.get("output", saved)
            template_version = saved.get("template_version", "extract-1")
            model = saved.get("model")
            out.raw_reused = True
        else:
            epoch_before = self._epoch()
            template = load("extract")
            template_version = template.version
            model_items = [safe for item in items if (safe := self._model_item(item, drawer)) is not None]
            data, bg_res = await self._call_model(job_id, mode, model_items, related, template, job_label,
                                                  persona=persona, names=names)
            model = bg_res.model
            saved = {"output": self._checks.redact_secrets(data), "template_version": template_version,
                     "model": model}
            with transaction(self._conn):
                if self._epoch() == epoch_before:
                    self._conn.execute("UPDATE extraction_jobs SET raw=? WHERE id=?",
                                       (json.dumps(saved, ensure_ascii=False), job_id))
        by_ref = {it.ref: it for it in items}
        related_ids = {r.id for r in related}
        # 2. skipped
        for sk in data.get("skipped", []):
            ref = self._known_ref(sk["ref"], by_ref)
            self._log(job_id, ref, sk["reason"] if ref != "?" else "bad_ref", template_version)
        # 3. 逐个候选
        for n, cand in enumerate(data.get("candidates", [])):
            try:
                await self._handle(job_id, n, cand, by_ref, items, related_ids, drawer, choose_drawer,
                                   ask_guesses, force_new, template_version, model, out, persona=persona)
            except WriteRejected as e:
                ref = self._known_ref(self._first_ref(cand), by_ref)
                out.rejected.append((ref, e.reason))
                self._log(job_id, ref, e.reason, template_version)
        # 6. 收尾
        with transaction(self._conn):
            self._conn.execute(
                "UPDATE extraction_jobs SET state=?, raw=NULL, result=?, done_at=? WHERE id=?",
                ("pending" if defer_finish else "done",
                 json.dumps({"created": out.created, "updated": out.updated, "asked": out.asked,
                             "disputed": out.disputed, "rejected": out.rejected,
                             "permission_hint": out.permission_hint}),
                 None if defer_finish else now_iso(), job_id))
        return out

    async def _call_model(self, job_id, mode, items, related, tmpl, job_label=None, *,
                          persona: str = DEFAULT_PERSONA, names: Sequence[str] | None = None):
        items_text = "\n".join(self._item_line(it) for it in items)
        related_text = "\n".join(
            f"[{r.id}] {r.block}/{r.sub_item or ''} {r.status} {r.content}" for r in related) or "（无）"
        use_names = list(names) if names is not None else list(self._names())
        system, user = tmpl.render(items=items_text, related=related_text, mode=mode,
                                   today=now_iso()[:10], names=", ".join(use_names),
                                   who=who_label(self._conn, persona))
        return await self._bg.complete_json(job_label or f"extract:{self._kind(job_id)}:{self._ref(job_id)}",
                                            tmpl.version, system, user, EXTRACT_SCHEMA)

    def _item_line(self, it: InputItem) -> str:
        who = {"you": "用户", "agent": "agent", "user_material": "用户写的", "other_material": "别人写的"}[it.who]
        head = f"[{it.ref}] {who}"
        if it.label:
            head += f" · {it.label}"
        return f"{head}（{it.at}）：{it.text}"

    def _model_item(self, item: InputItem, drawer: str) -> InputItem | None:
        if item.ref.startswith("c"):
            chunk = self._materials.chunk(int(item.ref[1:]))
            if chunk is None:
                return None
            material = self._materials.get(chunk.material_id)
            if (material.drawer != drawer or not self._materials.is_live(material.id, None)
                    or chunk.role in ("deletion", "revision_before")):
                return None
            if chunk.role == "revision":
                _, marker, text = item.text.partition("\n改后：")
                return replace(item, text=text) if marker else None
            return item
        source = SourceRef(kind="entry", role=SourceRole.USER, entry_id=int(item.ref[1:]),
                           char_start=0, char_end=len(item.text))
        return item if self._checks.source_drawer(source) in (None, drawer) else None

    def _kind(self, job_id):
        r = self._conn.execute("SELECT kind FROM extraction_jobs WHERE id=?", (job_id,)).fetchone()
        return r[0] if r else "task"

    def _ref(self, job_id):
        r = self._conn.execute("SELECT ref FROM extraction_jobs WHERE id=?", (job_id,)).fetchone()
        return r[0] if r else ""

    def _first_ref(self, cand) -> str:
        srcs = cand.get("sources") if isinstance(cand, dict) else None
        if isinstance(srcs, list) and srcs and isinstance(srcs[0], dict):
            return srcs[0].get("ref", "?")
        return "?"

    @staticmethod
    def _known_ref(ref, by_ref) -> str:
        return ref if isinstance(ref, str) and ref in by_ref and re.fullmatch(r"[ec][0-9]+", ref) else "?"

    def _log(self, job_id, ref, reason, template_version, record_id=None):
        self._conn.execute(
            "INSERT INTO extraction_log (job_id, ref, reason, record_id, template_version, at) "
            "VALUES (?,?,?,?,?,?)", (job_id, ref, reason, record_id, template_version, now_iso()))

    async def _handle(self, job_id, n, cand, by_ref, items, related_ids, drawer, choose_drawer, ask_guesses,
                      force_new, template_version, model, out: ExtractOutcome, *,
                      persona: str = DEFAULT_PERSONA):
        # 3.1 Schema
        try:
            jsonschema.validate(cand, CANDIDATE_SCHEMA)
        except jsonschema.ValidationError:
            raise WriteRejected("invalid")
        sources_spec = cand["sources"]
        # 3.2 ref 都在本次 items；relation.record_id 必须在 related
        for s in sources_spec:
            if s["ref"] not in by_ref:
                raise WriteRejected("bad_ref")
        rel = {"kind": "new"} if force_new else cand["relation"]
        if rel["kind"] != "new":
            if rel.get("record_id") not in related_ids:
                raise WriteRejected("bad_ref")
        if cand.get("tag") == "principle" and (cand["type"] != "preference" or cand["block"] != "deciding"):
            raise WriteRejected("bad_role")
        # 3.3 引用核对 + 3.4 来源角色
        refs: list[SourceRef] = []
        quotes: list[str] = []
        roles: list[SourceRole] = []
        item_index = {it.ref: i for i, it in enumerate(items)}
        for s in sources_spec:
            it = by_ref[s["ref"]]
            pos = it.text.find(s["quote"])
            if pos < 0:
                raise WriteRejected("quote_mismatch")
            cs, ce = pos, pos + len(s["quote"])
            role, entry_id, confirm_entry_id, material_id, chunk_id, chunk_loc, fingerprint = \
                self._resolve_source(it, s["quote"], cand, items, item_index)
            refs.append(SourceRef(kind="entry" if it.ref[0] == "e" else "material", role=role,
                                  char_start=cs, char_end=ce, entry_id=entry_id,
                                  confirm_entry_id=confirm_entry_id, material_id=material_id,
                                  chunk_id=chunk_id, chunk_loc=chunk_loc, fingerprint=fingerprint))
            quotes.append(s["quote"])
            roles.append(role)
        # 3.5 角色限制：OTHER_MATERIAL 必须 fact、无 tag、块在 OTHER_MATERIAL_BLOCKS
        if any(r is SourceRole.OTHER_MATERIAL for r in roles):
            if cand["type"] != "fact" or cand.get("tag") or cand["block"] not in OTHER_MATERIAL_BLOCKS:
                raise WriteRejected("bad_role")
        # 3.6 held_out 材料
        for sref in refs:
            if sref.kind == "material" and self._material_status(sref.material_id) == "held_out":
                raise WriteRejected("held_out")
        # 3.7 历史文字 old_view
        for sref, s in zip(refs, sources_spec):
            if sref.kind == "material" and self._is_old_view(sref, by_ref[s["ref"]]):
                raise WriteRejected("old_view")
        # 3.8 授权类说法
        texts = [cand["content"]] + quotes
        if any(any(p.lower() in x.lower() for p in PERMISSION_PHRASES) for x in texts):
            if any(r is SourceRole.USER for r in roles):
                out.permission_hint = True
            raise WriteRejected("permission")
        # 3.9 私事
        if cand["block"] == "life" or any(any(w.lower() in x.lower() for w in PRIVATE_WORDS) for x in texts):
            if not any(r is SourceRole.USER for r in roles):
                raise WriteRejected("private")
        # 4. 拼 Draft
        draft = self._build_draft(cand, refs, quotes, roles, drawer, choose_drawer, template_version, model,
                                  persona=persona)
        self._checks.check(draft)
        self._checks.check_drawer(draft.drawer, refs)
        # 5. 放进记忆
        if self._place is not None:
            ref0 = f"e{refs[0].entry_id}" if refs[0].entry_id is not None else (
                f"c{refs[0].chunk_id}" if refs[0].chunk_id is not None else "?")
            verified = Verified(n=n, draft=draft, relation=rel["kind"], related_id=rel.get("record_id"),
                                self_description=cand.get("self_description", False),
                                principle=cand.get("principle"), ref=ref0, context_old=rel.get("context_old"))
            placed = await self._place(job_id, verified, ask_guesses)
            if placed.kind == "dropped":
                raise WriteRejected(placed.reason or "invalid")
            if placed.record_id is not None:
                if placed.kind in {"created", "context", "superseded"}:
                    out.created.append(placed.record_id)
                if placed.kind in {"confirmed", "superseded"}:
                    out.updated.append(placed.record_id)
                if placed.kind == "disputed":
                    out.disputed.append(placed.record_id)
            if placed.ask_id is not None:
                out.asked.append(placed.ask_id)
        else:
            res = self._memory.create(f"{job_id}:{n}", draft)
            if res.created:
                out.created.append(res.record_id)


    def _resolve_source(self, it: InputItem, quote: str, cand: dict, items, item_index):
        """返回 (role, entry_id, confirm_entry_id, material_id, chunk_id, chunk_loc, fingerprint)。
        agent 来源要核对 confirm_ref；否则抛 WriteRejected(no_confirm)。"""
        if it.ref[0] == "e":
            entry_id = int(it.ref[1:])
            if it.who == "you":
                return SourceRole.USER, entry_id, None, None, None, None, None
            # agent：要有 confirm_ref，且是这条 agent 之后第一个 you
            confirm_ref = cand.get("confirm_ref")
            if not confirm_ref or confirm_ref not in item_index:
                raise WriteRejected("no_confirm")
            agent_pos = item_index[it.ref]
            next_pos = agent_pos + 1
            if next_pos >= len(items) or items[next_pos].who != "you" or confirm_ref != items[next_pos].ref:
                raise WriteRejected("no_confirm")
            reply = items[next_pos].text.strip()
            if not self._clearly_confirms(reply, quote, has_options=len(_OPTION_RE.findall(it.text)) >= 2):
                raise WriteRejected("no_confirm")
            return SourceRole.AGENT_CONFIRMED, entry_id, int(confirm_ref[1:]), None, None, None, None
        # material
        chunk_id = int(it.ref[1:])
        ch = self._materials.chunk(chunk_id)
        material_id = ch.material_id if ch else None
        mat = self._materials.get(material_id) if material_id else None
        role = SourceRole.USER_MATERIAL if it.who == "user_material" else SourceRole.OTHER_MATERIAL
        return (role, None, None, material_id, chunk_id, ch.loc if ch else None,
                mat.fingerprint if mat else None)

    @staticmethod
    def _clearly_confirms(reply: str, quote: str, *, has_options: bool) -> bool:
        assent = _AFFIRMATIVE.match(reply)
        if not assent or _QUALIFIED.search(reply):
            return False
        detail = _ASSENT_PREFIX.sub("", reply[assent.end():], count=1).strip(" \t，。！、,.!；;：:").casefold()
        if not detail or detail in _ASSENT_FILLERS:
            return not has_options
        return detail in quote.casefold()

    def _material_status(self, material_id: str | None) -> str | None:
        if material_id is None:
            return None
        try:
            return self._materials.get(material_id).status
        except KeyError:
            return None

    def _is_old_view(self, sref: SourceRef, it: InputItem) -> bool:
        ch = self._materials.chunk(sref.chunk_id) if sref.chunk_id is not None else None
        if ch is not None:
            if ch.role == "revision":
                marker = it.text.find("\n改后：")
                if marker < 0 or sref.char_start < marker + len("\n改后："):
                    return True
            if ch.role in ("deletion", "revision_before"):
                return True
        if self._material_status(sref.material_id) == "replaced":
            return True
        return False

    def _build_draft(self, cand, refs, quotes, roles, drawer, choose_drawer, template_version, model, *,
                     persona: str = DEFAULT_PERSONA) -> Draft:
        has_user = any(r is SourceRole.USER for r in roles)
        has_agent_confirmed = any(r is SourceRole.AGENT_CONFIRMED for r in roles)
        has_other = any(r is SourceRole.OTHER_MATERIAL for r in roles)
        only_user_material = all(r is SourceRole.USER_MATERIAL for r in roles)
        inferred = cand.get("inferred", False)
        if has_user or has_agent_confirmed:
            status, confirmed = RecordStatus.ACTIVE, True
        elif has_other:
            status, confirmed = RecordStatus.GUESS, False
        elif only_user_material:
            status = RecordStatus.GUESS if inferred else RecordStatus.ACTIVE
            confirmed = False
        else:
            status, confirmed = RecordStatus.GUESS, False
        # 抽屉
        from megent.drawers import Drawer
        cand_drawer = str(Drawer.parse(cand["drawer"]))
        draw = cand_drawer if choose_drawer and cand_drawer != "both" else str(Drawer.parse(drawer))
        return Draft(
            type=RecordType(cand["type"]),
            content=cand["content"],
            drawer=draw,
            block=cand["block"],
            sources=tuple(refs),
            quotes=tuple(quotes),
            sub_item=cand.get("sub_item"),
            project=cand.get("project"),
            tag=cand.get("tag"),
            status=status,
            confirmed=confirmed,
            context=cand.get("context"),
            not_applicable=cand.get("not_applicable"),
            terms=tuple(cand.get("terms", [])),
            valid_from=cand.get("valid_from"),
            valid_to=cand.get("valid_to"),
            template_version=template_version,
            model=model,
            persona_id=persona)
