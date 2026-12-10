"""我的档案，"你对我了解多少"（第 5.6 节）。
export：交给 DraftWriter 写 kind="profile" 的整份档案，并作为文件发出。
overview：把还算数的记录（active、guess）按块列给后台模型，回答原样作为模型写的文字发出。
问句里有"工作"或 work 时只看 bank、both 的记录。日志只记编号个数，不记正文。
"""
from __future__ import annotations
import json
import logging
import re
import sqlite3
from megent.distill.draft import DraftWriter
from megent.db import transaction
from megent.i18n import t
from megent.logs import log_event
from megent.memory.blocks import BLOCKS
from megent.memory.store import MemoryStore, Record, RecordStatus
from megent.outbox import Notifier, OutgoingKind
from megent.prompts.templates import load
log = logging.getLogger("megent.profile")
_STATUSES = (RecordStatus.ACTIVE, RecordStatus.GUESS)
_ALL_DRAWERS = ("work", "personal", "both")
_WORK_DRAWERS = ("work", "both")
_WORK = re.compile(r"工作|\bwork", re.IGNORECASE)
def _order(rec: Record) -> tuple:
    return (rec.created_at, rec.seq)
def _line(rec: Record) -> str:
    guess = t("profile.guess") if rec.status == RecordStatus.GUESS else ""
    return f"[{rec.id}] {t(f'map.{rec.block}')} {rec.status} {rec.content}{guess}"
class ProfileService:
    def __init__(self, conn: sqlite3.Connection, memory: MemoryStore, drafts: DraftWriter, bg,
                 notifier: Notifier) -> None:
        self._conn = conn
        self._memory = memory
        self._drafts = drafts
        self._bg = bg
        self._notifier = notifier
    @property
    def _template(self):
        return load("overview")
    async def export(self, *, op_ref: str | None = None) -> int:
        """写"我的档案"并作为文件发出，返回那条文件消息的 outgoing id。"""
        existing = self._sent(op_ref)
        if existing is not None:
            return existing
        draft_id = await self._drafts.write("profile", op_ref=op_ref)
        row = self._drafts.get(draft_id)
        found = None
        if row is not None:
            found = self._conn.execute(
                "SELECT id FROM outgoing WHERE kind=? AND json_extract(body, '$.path')=? "
                "ORDER BY id DESC LIMIT 1", (str(OutgoingKind.FILE), row.file_path)).fetchone()
        oid = found[0] if found is not None else self._sent(op_ref)
        if oid is None:
            raise RuntimeError(f"profile file message not found for {draft_id}")
        log_event(log, "profile.exported", draft_id=draft_id, outgoing_id=oid)
        return oid

    def _sent(self, op_ref: str | None) -> int | None:
        if op_ref is None:
            return None
        row = self._conn.execute("SELECT id FROM outgoing WHERE json_extract(body,'$.op_ref')=?",
                                 (op_ref,)).fetchone()
        return row[0] if row else None

    async def overview(self, text: str, *, op_ref: str | None = None) -> int:
        """回答"你对我（的工作）了解多少"，返回 outgoing id。"""
        existing = self._sent(op_ref)
        if existing is not None:
            return existing
        drawers = _WORK_DRAWERS if _WORK.search(text or "") else _ALL_DRAWERS
        sections: list[str] = []
        versions: dict[str, int] = {}
        for block, subs in BLOCKS.items():
            recs = sorted(self._memory.find(drawers=drawers, statuses=_STATUSES, block=block), key=_order)
            lines = [t(f"map.{block}")]
            lines += [_line(r) for r in recs]
            versions.update((r.id, r.version) for r in recs)
            covered = {r.sub_item for r in recs if r.sub_item}
            empty = [t(f"sub.{s}") for s in subs if s not in covered]
            if empty:
                lines.append(t("profile.empty", items=t("profile.list_sep").join(empty)))
            sections.append("\n".join(lines))
        tmpl = self._template
        system, user = tmpl.render(records="\n\n".join(sections))
        result = await self._bg.complete("overview", tmpl.version, system, user)
        with transaction(self._conn):
            current = {r.id: r.version for r in self._memory.get_many(versions) if r.status in _STATUSES}
            body = ({"text": result.text, "record_ids": list(versions)} if current == versions
                    else {"text_key": "profile.changed"})
            if op_ref is not None:
                body["op_ref"] = op_ref
            oid = self._notifier.enqueue(None, OutgoingKind.TEXT, body)
        await self._notifier.announce(oid)
        log_event(log, "profile.overview", work_only=drawers == _WORK_DRAWERS, records=len(versions),
                  outgoing_id=oid)
        return oid
