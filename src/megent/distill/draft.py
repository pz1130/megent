"""出"关于你"初稿和"我的档案"（第 4.4 节第 5 步、第 5.6、5.7 节）。
做法：先记下用到的每条记录的 (编号, 版本)，再等模型写速写和各章结论；之后是一段没有 await 的同步代码：
重新读记录 → 条目按刚读出的记录写（不在了的去掉，改过的用新正文）→ 用到"变了"的记录的结论、速写行整段不用
→ 写文件 → 一个事务里登记 drafts、draft_items 和要发的消息。"忘掉"、纠正也是同步写，插不进这一段，
所以文件里不会有已经忘掉的话，之后的"忘掉"也一定能从发件箱找到这份文件。
条目文字就是记录原文，不经模型；依据只写来源的位置名，不抄原话。日志只记编号和个数，不记正文。
"""
from __future__ import annotations
import asyncio
import logging
import re
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from megent.cards import CardOption, CardService
from megent.db import now_iso, transaction
from megent.distill.docx_out import Chapter, write_docx
from megent.habits.apply import HabitApplier
from megent.i18n import fmt_date, t
from megent.logs import log_event
from megent.materials.store import MaterialStore
from megent.memory.blocks import BLOCKS
from megent.memory.sketch import Sketch
from megent.memory.store import MemoryStore, Record, RecordStatus, RecordType
from megent.models.background import BadModelOutput
from megent.outbox import Notifier, OutgoingKind
from megent.paths import Paths
from megent.prompts.templates import load
log = logging.getLogger("megent.distill.draft")
MAX_ITEMS_PER_CHAPTER = 25
DOC_MARKER = re.compile(r"^〔档案 (d_[0-9a-f]{8})〕$")
CHAPTER_SCHEMA = {"type": "object", "required": ["conclusion", "record_ids"], "additionalProperties": False,
                  "properties": {"conclusion": {"type": "string", "maxLength": 400},
                                 "record_ids": {"type": "array", "items": {"type": "string"}}}}
KINDS = ("draft", "profile")
_LIVE = (RecordStatus.ACTIVE, RecordStatus.GUESS, RecordStatus.DISPUTED)
_DRAWERS = ("work", "personal", "both")
@dataclass(frozen=True)
class DraftRow:
    id: str
    kind: str
    run_id: str | None
    file_path: str
    status: str
    card_id: str | None
def _row(r) -> DraftRow:
    return DraftRow(id=r[0], kind=r[1], run_id=r[2], file_path=r[3], status=r[4], card_id=r[5])
_ROW_COLS = "id, kind, run_id, file_path, status, card_id"
def _order(rec: Record) -> tuple:
    """来源多的在前；一样多的，先记下的在前。"""
    return (-len(rec.sources), rec.created_at, rec.seq)
def _date_of(value) -> date | None:
    """ISO 时间串（或只有日期）→ 本地日期；认不出来就是 None。"""
    if not isinstance(value, str) or not value.strip():
        return None
    s = value.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            return date.fromisoformat(s[:10])
        except ValueError:
            return None
    if dt.tzinfo is not None:
        dt = dt.astimezone()
    return dt.date()
def _input_line(rec: Record) -> str:
    where = rec.sub_item or rec.block
    return f"[{rec.id}] {rec.drawer} {where} {rec.status} {rec.content}"
class DraftWriter:
    def __init__(self, conn: sqlite3.Connection, paths: Paths, memory: MemoryStore, materials: MaterialStore,
                 sketch: Sketch, bg, notifier: Notifier, cards: CardService) -> None:
        self._conn = conn
        self._paths = paths
        self._memory = memory
        self._materials = materials
        self._sketch = sketch
        self._bg = bg
        self._notifier = notifier
        self._cards = cards
        self._last_path: Path | None = None
    @property
    def _template(self):
        return load("chapter")
    # ---- 生成 ----
    async def write(self, kind: str, run_id: str | None = None, *, op_ref: str | None = None) -> str:
        if kind not in KINDS:
            raise ValueError(f"unknown draft kind: {kind}")
        is_draft = kind == "draft"
        existing = self._existing(kind, run_id, op_ref)
        if existing is not None:
            return existing
        # 第 1、2 步开始前：这一次用到的记录和它们的版本
        per_block: dict[str, list[Record]] = {}
        for block in BLOCKS:
            per_block[block] = sorted(self._memory.find(drawers=_DRAWERS, statuses=_LIVE, block=block),
                                      key=_order)
        versions = {r.id: r.version for recs in per_block.values() for r in recs}
        habit_ids = set()
        if not is_draft:
            habit_ids = {r["record_id"] for r in HabitApplier(self._conn, self._memory).rows()}
            per_block = {block: [r for r in recs if r.type is not RecordType.HABIT]
                         for block, recs in per_block.items()}
        # 第 1 步：速写
        sketch = await self._sketch.draft_lines() if is_draft else self._sketch.lines()
        # 第 2 步：逐块写结论
        conclusions: dict[str, tuple[str, tuple[str, ...]]] = {}
        for block, recs in per_block.items():
            if not recs:
                continue
            got = await self._conclusion(kind, block, recs)
            if got is not None:
                conclusions[block] = got
        # 第 3–5 步：从这里到登记完，中间没有 await
        draft_id, oids = self._finish(kind, run_id, per_block, versions, habit_ids, sketch, conclusions, op_ref)
        # 提交之后再通知
        for oid in oids:
            await self._notifier.announce(oid)
        if is_draft:
            try:
                await asyncio.wait_for(self._cards.push("home.changed", {}), self._notifier.push_timeout_s)
            except Exception as e:          # 推送出错只记日志：客户端下次打开会重新读
                log_event(log, "draft.push_failed", error_type=type(e).__name__)
        return draft_id
    async def _conclusion(self, kind: str, block: str, recs: list[Record]) -> tuple[str, tuple[str, ...]] | None:
        tmpl = self._template
        system, user = tmpl.render(records="\n".join(map(_input_line, recs)))
        try:
            data, _ = await self._bg.complete_json(f"draft:{kind}", tmpl.version, system, user, CHAPTER_SCHEMA)
        except BadModelOutput:
            log_event(log, "draft.conclusion_dropped", block=block, reason="bad_output")
            return None
        text = data["conclusion"].strip()
        ids = tuple(dict.fromkeys(data["record_ids"]))
        if not text:
            return None
        in_block = {r.id for r in recs}
        if not ids or not all(i in in_block for i in ids):
            log_event(log, "draft.conclusion_dropped", block=block, reason="bad_ref")
            return None
        # 生成文本可受到整章输入影响，忘掉时需要覆盖模型看过的全部记录。
        return text, tuple(r.id for r in recs)
    def _finish(self, kind: str, run_id: str | None, per_block: dict[str, list[Record]],
                versions: dict[str, int], habit_ids: set[str], sketch,
                conclusions: dict[str, tuple[str, tuple[str, ...]]], op_ref: str | None) -> tuple[str, list[int]]:
        is_draft = kind == "draft"
        existing = self._existing(kind, run_id, op_ref)
        if existing is not None:
            return existing, []
        today = datetime.now(timezone.utc).date().isoformat()
        # 3.1 重新读，找出"变了"的
        current = {r.id: r for r in self._memory.get_many(versions)}
        changed: set[str] = set()
        for rid, v in versions.items():
            rec = current.get(rid)
            if (rec is None or rec.status not in _LIVE or rec.version != v
                    or (rec.valid_to is not None and rec.valid_to[:10] < today)):
                changed.add(rid)
        # 3.3 模型写的部分：用到"变了"或本次没登记的记录，整段不用
        accepted_sketch = [line for line in sketch
                           if all(i in versions and i not in changed for i in line.record_ids)]
        sketch_lines = [line.text for line in accepted_sketch]
        dependencies = dict.fromkeys(rid for line in accepted_sketch for rid in line.record_ids)
        dropped_sketch = len(sketch) - len(sketch_lines)
        chapters: list[Chapter] = []
        items_db: list[tuple[str, str, int, str]] = []      # (编号, 记录编号, 版本, 原文)
        dropped_items = dropped_conclusions = 0
        for n, (block, recs) in enumerate(per_block.items(), 1):
            # 3.2 条目按刚读出的记录写；不在了的、换了块或抽屉的去掉；3.4 期间新建的不补
            listed: list[Record] = []
            for old in recs:
                rec = current.get(old.id)
                if (rec is None or rec.status not in _LIVE or rec.block != block or rec.drawer != old.drawer
                        or (rec.valid_to is not None and rec.valid_to[:10] < today)):
                    dropped_items += 1
                    continue
                listed.append(rec)
            listed.sort(key=_order)
            covered = {r.sub_item for r in listed if r.sub_item}
            shown = listed[:MAX_ITEMS_PER_CHAPTER] if is_draft else listed
            more = (t("profile.more", count=len(listed) - len(shown))
                    if is_draft and len(listed) > len(shown) else None)
            items = []
            for i, rec in enumerate(shown, 1):
                number = f"{n}.{i}"
                items.append((number, self._item_text(rec), self._basis(rec)))
                items_db.append((number, rec.id, rec.version, rec.content))
            conclusion = None
            if block in conclusions:
                text, ids = conclusions[block]
                if any(i in changed for i in ids):
                    dropped_conclusions += 1
                else:
                    conclusion = text
                    dependencies.update(dict.fromkeys(ids))
            empty = [t(f"sub.{s}") for s in BLOCKS[block] if s not in covered]
            empty_line = (t("profile.empty", items=t("profile.list_sep").join(empty)) if empty
                          else t("profile.none_empty"))
            chapters.append(Chapter(number=n, title=t("profile.chapter", n=n, block=t(f"map.{block}")),
                                    conclusion=conclusion, items=items, empty_line=empty_line, more_line=more))
        if not is_draft:
            chapter_number = len(chapters) + 1
            lines = []
            for habit in HabitApplier(self._conn, self._memory).rows():
                if habit["record_id"] not in habit_ids:
                    continue
                number = f"{chapter_number}.{len(lines) + 1}"
                last = _date_of(habit["last_used_at"])
                line = t("habit.list_line", n=number, context=habit["context"], practice=habit["content"],
                         evidence=habit["evidence"], last=fmt_date(last) if last else t("habit.last_unused"))
                lines.append(line + (t("habit.list_paused") if habit["paused"] else ""))
                items_db.append((number, habit["record_id"], habit["version"], habit["content"]))
            chapters.append(Chapter(chapter_number, t("habit.list_title"), "\n".join(lines), [],
                                    "" if lines else t("habit.list_empty"), None))
        # 第 4 步：写文件
        draft_id = "d_" + secrets.token_hex(4)
        title = t("profile.title_draft") if is_draft else t("profile.title")
        path = self._new_path(kind, draft_id)
        write_docx(path, title, t("profile.generated_at", date=fmt_date(datetime.now().astimezone().date())),
                   t("profile.sketch"), t("profile.sketch_preview") if is_draft else None, sketch_lines,
                   chapters, doc_marker=f"〔档案 {draft_id}〕")
        self._last_path = path
        # 第 4、5 步的登记：一个事务
        dependencies.update(dict.fromkeys(rid for _, rid, _, _ in items_db))
        try:
            with transaction(self._conn):
                card_id = None
                body = {
                    "name": f"{title}.docx", "path": str(path), "record_ids": list(dependencies),
                    "draft_id": draft_id}
                if op_ref is not None:
                    body["op_ref"] = op_ref
                oids = [self._notifier.enqueue(None, OutgoingKind.FILE, body)]
                if is_draft:
                    oids.append(self._notifier.enqueue(None, OutgoingKind.TEXT, {"text_key": "import.draft_sent"}))
                    card_id, card_oid = self._cards.create_in_txn(
                        None, "draft_done", {"text_key": "import.card_done_reading"},
                        [CardOption("done", label_key="import.done_reading")],
                        data={"draft_id": draft_id, "run_id": run_id})
                    oids.append(card_oid)
                self._conn.execute(
                    "INSERT INTO drafts (id, kind, run_id, file_path, status, card_id, created_at, op_ref) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (draft_id, kind, run_id, str(path), "open" if is_draft else "closed", card_id, now_iso(), op_ref))
                self._conn.executemany(
                    "INSERT INTO draft_items (draft_id, number, record_id, record_version, text) VALUES (?,?,?,?,?)",
                    [(draft_id, num, rid, ver, text) for num, rid, ver, text in items_db])
        except BaseException:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            raise
        log_event(log, "draft.written", kind=kind, draft_id=draft_id, run_id=run_id, items=len(items_db),
                  dropped_items=dropped_items, dropped_conclusions=dropped_conclusions,
                  dropped_sketch_lines=dropped_sketch)
        return draft_id, oids
    def _new_path(self, kind: str, draft_id: str) -> Path:
        d = self._paths.exports_dir
        d.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = d / f"{kind}-{stamp}.docx"
        if path.exists():
            path = d / f"{kind}-{stamp}-{draft_id}.docx"
        return path

    def _existing(self, kind: str, run_id: str | None, op_ref: str | None) -> str | None:
        if op_ref is not None:
            row = self._conn.execute("SELECT id FROM drafts WHERE kind=? AND op_ref=?", (kind, op_ref)).fetchone()
        elif kind == "draft" and run_id is not None:
            row = self._conn.execute("SELECT id FROM drafts WHERE kind='draft' AND run_id=? ORDER BY rowid LIMIT 1",
                                     (run_id,)).fetchone()
        else:
            return None
        return row[0] if row else None
    # ---- 条目文字和依据 ----
    @staticmethod
    def _item_text(rec: Record) -> str:
        marks = ""
        if rec.status == RecordStatus.GUESS:
            marks += t("profile.guess")
        elif rec.status == RecordStatus.DISPUTED:
            marks += t("profile.disputed")
        marks += t("profile.drawer", drawer=t(f"drawer.{rec.drawer}"))
        return rec.content + marks
    def _basis(self, rec: Record) -> str:
        labels: list[str] = []
        for s in rec.sources:
            label = None
            if s.material_id is not None:
                try:
                    mat = self._materials.get(s.material_id)
                except KeyError:
                    continue
                d = _date_of(mat.meta.get("modified") if isinstance(mat.meta, dict) else None)
                label = t("profile.source_material", path=mat.rel_path, date=fmt_date(d)) if d else mat.rel_path
            elif s.entry_id is not None:
                r = self._conn.execute("SELECT created_at FROM entries WHERE id=?", (s.entry_id,)).fetchone()
                d = _date_of(r[0]) if r else None
                if d is None:
                    continue
                label = t("profile.source_chat", date=fmt_date(d))
            if label and label not in labels:
                labels.append(label)
        return t("profile.evidence", sources=t("profile.list_sep").join(labels)) if labels else ""
    # ---- 读 ----
    @property
    def cards(self) -> CardService:
        """发"看完了"卡的那个卡片服务（Task 23 在上面登记 draft_done 卡的回调）。"""
        return self._cards
    def get(self, draft_id: str) -> DraftRow | None:
        r = self._conn.execute(f"SELECT {_ROW_COLS} FROM drafts WHERE id=?", (draft_id,)).fetchone()
        return _row(r) if r else None
    def open_draft(self) -> DraftRow | None:
        r = self._conn.execute(f"SELECT {_ROW_COLS} FROM drafts WHERE kind='draft' AND status='open' "
                               "ORDER BY created_at DESC, rowid DESC LIMIT 1").fetchone()
        return _row(r) if r else None
    def _item(self, draft_id: str, number: str, col: str):
        r = self._conn.execute(f"SELECT {col} FROM draft_items WHERE draft_id=? AND number=?",
                               (draft_id, number)).fetchone()
        return r[0] if r else None
    def item_record(self, draft_id: str, number: str) -> str | None:
        return self._item(draft_id, number, "record_id")
    def item_text(self, draft_id: str, number: str) -> str | None:
        return self._item(draft_id, number, "text")
    def item_version(self, draft_id: str, number: str) -> int | None:
        return self._item(draft_id, number, "record_version")
    def close(self, draft_id: str) -> None:
        with transaction(self._conn):
            self._conn.execute("UPDATE drafts SET status='closed' WHERE id=?", (draft_id,))
        log_event(log, "draft.closed", draft_id=draft_id)
