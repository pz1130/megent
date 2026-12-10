"""速写（第 5.7 节）：从有效记录生成的一页"用户是个什么样的人"，分 both / bank / personal 三段。
每一行挂着依据记录和它们生成时的版本。读的时候（lines、text_for）和存的时候（regenerate 的写库事务里）
都逐行核对：依据记录还在、是 ACTIVE、版本没变、没过期、抽屉仍对得上这一段；对不上的行当场删掉。
日志只记原因码，不记正文。
"""
from __future__ import annotations
import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from megent.db import now_iso, transaction
from megent.logs import log_event
from megent.memory.store import MemoryStore, Record, RecordStatus
from megent.personas import DEFAULT_PERSONA, who_label
from megent.prompts.templates import load
SKETCH_MAX_CHARS = 1000
SKETCH_SCHEMA = {"type": "object", "required": ["lines"], "properties": {"lines": {"type": "array", "maxItems": 40,
    "items": {"type": "object", "required": ["segment", "text", "record_ids"], "additionalProperties": False,
              "properties": {"segment": {"enum": ["both", "work", "personal"]},
                             "text": {"type": "string", "minLength": 1, "maxLength": 200},
                             "record_ids": {"type": "array", "minItems": 1, "items": {"type": "string"}}}}}}}
SEGMENTS = ("both", "work", "personal")
# 每一段能挂哪些抽屉的记录。
_SEGMENT_DRAWERS = {"both": frozenset({"both"}), "work": frozenset({"work", "both"}),
                    "personal": frozenset({"personal", "both"})}
log = logging.getLogger("megent.memory.sketch")
@dataclass(frozen=True)
class SketchLine:
    segment: str
    ord: int
    text: str
    record_ids: tuple[str, ...]
@dataclass(frozen=True)
class SketchDiff:
    added: tuple[str, ...]
    removed: tuple[str, ...]
@dataclass(frozen=True)
class _Draft:
    lines: list[SketchLine]
    versions: list[dict[str, int]]
    template_version: str | None
    model: str | None
def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()
def _usable(rec: Record) -> bool:
    """能当速写依据：ACTIVE，且不是没确认的原则。"""
    return rec.status == RecordStatus.ACTIVE and not (rec.tag == "principle" and not rec.confirmed)
def _input_line(rec: Record) -> str:
    where = f"{rec.block}/{rec.sub_item}" if rec.sub_item else rec.block
    return f"[{rec.id}] {rec.drawer} {where} {rec.content}"
class Sketch:
    def __init__(self, conn: sqlite3.Connection, memory: MemoryStore, bg) -> None:
        self._conn = conn
        self._memory = memory
        self._bg = bg
    @property
    def _template(self):
        return load("sketch")
    # ---- 生成 ----
    async def draft_lines(self, *, persona: str = DEFAULT_PERSONA) -> list[SketchLine]:
        """生成并核对，但不保存（初稿第一页的预览用）。"""
        return (await self._draft(persona=persona)).lines
    async def regenerate(self, *, persona: str = DEFAULT_PERSONA) -> SketchDiff:
        """生成、核对、保存，返回和上一版比改了哪几行。写库事务里按当前记录再核一遍。"""
        d = await self._draft(persona=persona)
        with transaction(self._conn):
            old = [line.text for line in self.lines(persona=persona)]
            keep: list[tuple[SketchLine, dict[str, int]]] = []
            for line, versions in zip(d.lines, d.versions):
                reason = self._stale_reason(line.segment, versions, persona=persona)
                if reason is not None:
                    log_event(log, "sketch.line_dropped", reason=f"late_{reason}")
                    continue
                keep.append((line, versions))
            self._conn.execute("DELETE FROM sketch_lines WHERE persona_id=?", (persona,))
            new: list[str] = []
            for i, (line, versions) in enumerate(keep):
                self._conn.execute(
                    "INSERT INTO sketch_lines (segment, ord, text, record_ids, record_versions, persona_id) "
                    "VALUES (?,?,?,?,?,?)",
                    (line.segment, i, line.text, json.dumps(list(line.record_ids)), json.dumps(versions), persona))
                new.append(line.text)
            self._conn.execute(
                "INSERT INTO sketch_meta (persona_id, generation, generated_at, template_version, model) "
                "VALUES (?, 1, ?, ?, ?) "
                "ON CONFLICT(persona_id) DO UPDATE SET generation=generation+1, generated_at=excluded.generated_at, "
                "template_version=excluded.template_version, model=excluded.model",
                (persona, now_iso(), d.template_version, d.model))
        old_set, new_set = set(old), set(new)
        added = tuple(dict.fromkeys(x for x in new if x not in old_set))
        removed = tuple(dict.fromkeys(x for x in old if x not in new_set))
        log_event(log, "sketch.regenerated", lines=len(new), added=len(added), removed=len(removed))
        return SketchDiff(added, removed)
    async def _draft(self, *, persona: str = DEFAULT_PERSONA) -> _Draft:
        tmpl = self._template
        records = [r for r in self._memory.find(drawers=list(SEGMENTS), statuses=[RecordStatus.ACTIVE],
                                                personas=[persona])
                   if _usable(r)]
        if not records:
            return _Draft([], [], tmpl.version, None)
        checked = []
        model = None
        for segment in SEGMENTS:
            if not any(r.drawer == segment for r in records):
                continue
            by_id = {r.id: r for r in records if r.drawer in _SEGMENT_DRAWERS[segment]}
            system, user = tmpl.render(segment=segment, records="\n".join(map(_input_line, by_id.values())),
                                       who=who_label(self._conn, persona))
            data, res = await self._bg.complete_json(f"sketch:{segment}", tmpl.version, system, user, SKETCH_SCHEMA)
            model = res.model
            for item in data["lines"]:
                text = item["text"].strip()
                ids = tuple(dict.fromkeys(item["record_ids"]))
                if not text or item["segment"] != segment or not all(i in by_id for i in ids):
                    log_event(log, "sketch.line_dropped", reason="invalid_segment_or_evidence")
                    continue
                checked.append((segment, text, ids, {i: by_id[i].version for i in ids}))
        lines: list[SketchLine] = []
        versions: list[dict[str, int]] = []
        total = 0
        for seg, text, ids, vers in checked:
            if self._stale_reason(seg, vers, persona=persona) is not None:
                continue
            if total + len(text) > SKETCH_MAX_CHARS:
                break                       # 按 both、bank、personal 依次收，一超过就停
            total += len(text)
            lines.append(SketchLine(seg, len(lines), text, ids))
            versions.append(vers)
        dropped = len(checked) - len(lines)
        if dropped:
            log_event(log, "sketch.line_dropped", reason="over_cap", count=dropped)
        return _Draft(lines, versions, tmpl.version, model)
    # ---- 读 ----
    def lines(self, *, persona: str = DEFAULT_PERSONA) -> list[SketchLine]:
        """当前各行（按 both、bank、personal 的生成次序）。返回前逐行核对，对不上的行当场删掉。"""
        with transaction(self._conn):
            row = self._conn.execute("SELECT template_version FROM sketch_meta WHERE persona_id=?", (persona,)).fetchone()
            version = row[0] if row is not None else None
            if version != self._template.version:
                self._conn.execute("DELETE FROM sketch_lines WHERE persona_id=?", (persona,))
                return []
            rows = self._conn.execute(
                "SELECT id, segment, ord, text, record_ids, record_versions FROM sketch_lines "
                "WHERE persona_id=? ORDER BY ord, id", (persona,)
            ).fetchall()
            out: list[SketchLine] = []
            stale: list[int] = []
            for row_id, seg, ordv, text, ids_json, vers_json in rows:
                reason = self._stale_reason(seg, json.loads(vers_json), persona=persona)
                if reason is not None:
                    stale.append(row_id)
                    log_event(log, "sketch.line_stale", reason=reason)
                    continue
                out.append(SketchLine(seg, ordv, text, tuple(json.loads(ids_json))))
            if stale:
                self._conn.executemany("DELETE FROM sketch_lines WHERE id=?", [(i,) for i in stale])
        return out
    def text_for(self, drawer: str, *, persona: str = DEFAULT_PERSONA) -> str:
        """"两边都管"一段 + 本抽屉一段，按 ord 排，换行连起来。"""
        want = {"both", drawer}
        return "\n".join(x.text for x in sorted(self.lines(persona=persona), key=lambda x: x.ord) if x.segment in want)
    def drop_record(self, record_id: str) -> int:
        """马上删掉挂着这条记录的行，返回删了几行。"""
        with transaction(self._conn):
            cur = self._conn.execute(
                "DELETE FROM sketch_lines WHERE EXISTS (SELECT 1 FROM json_each(sketch_lines.record_ids) "
                "WHERE json_each.value=?)", (record_id,))
            n = cur.rowcount
        if n:
            log_event(log, "sketch.record_dropped", lines=n)
        return n
    # ---- 核对 ----
    def _stale_reason(self, segment: str, versions: dict[str, int], *, persona: str | None = None) -> str | None:
        """依据记录有一条对不上就返回原因码；都对得上返回 None。"""
        if not versions:
            return "no_records"
        recs = {r.id: r for r in self._memory.get_many(versions)}
        today = _today()
        for rid, v in versions.items():
            rec = recs.get(rid)
            if rec is None:
                return "gone"
            if persona is not None and rec.persona_id != persona:
                return "persona"
            if not _usable(rec):
                return "status"
            if rec.version != v:
                return "version"
            if rec.valid_to is not None and rec.valid_to[:10] < today:
                return "expired"
            if rec.drawer not in _SEGMENT_DRAWERS.get(segment, frozenset()):
                return "drawer"
        return None
