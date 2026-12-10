"""记忆写入检查（第 2.4、8.4、8.11 节；附录 G、I）。

check：抽屉规则、秘密检查、"别再学回来"/学习开关。有问题抛 WriteRejected(理由码)。
check_new_sources：新写进来的来源还在不在（对话记录没删、材料仍 active、认可消息还在）。
source_blocked：第 9 步提取检查也用。
"""
from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence

from megent.memory.blocks import BOTH_OK_BLOCKS
from megent.memory.store import Draft, SourceRef, SourceRole, WriteRejected
from megent.secrets.redact import Redactor
from megent.secrets.sensitive import find_sensitive

PERMISSION_PHRASES = ("不用问", "不必问", "不用确认", "直接发", "直接付", "自动批准", "已经授权", "我授权",
                      "don't ask", "no need to ask", "without asking", "go ahead and send", "auto-approve",
                      "you are authorized", "i authorize",
                      "无需确认", "不必确认", "已授权", "自动发送", "不用审批", "不必审批", "跳过审批",
                      "no need to confirm", "just send", "already authorized", "auto-send", "skip approval")
PRIVATE_WORDS = ("病", "诊断", "药", "怀孕", "抑郁", "焦虑", "离婚", "恋爱", "分手", "工资", "存款", "负债",
                 "贷款", "党员", "宗教", "信仰", "diagnos", "pregnan", "depress", "divorce", "salary",
                 "debt", "religio")


class WriteChecks:
    def __init__(self, conn: sqlite3.Connection, redactor: Redactor,
                 material_path: Callable[[str], str | None] = lambda material_id: None,
                 material_live: Callable[[str, int | None], bool] = lambda material_id, chunk_id: True) -> None:
        self._conn = conn
        self._redactor = redactor
        self._material_path = material_path
        self._material_live = material_live

    def check(self, draft: Draft) -> None:
        # 1. 抽屉
        if draft.drawer == "both" and draft.block not in BOTH_OK_BLOCKS:
            raise WriteRejected("bad_role")
        # 2. 秘密
        self.check_draft_text(draft)
        # 3. 来源："别再学回来" / 学习开关
        for src in draft.sources:
            if self.source_blocked(src):
                raise WriteRejected("no_relearn")

    def check_draft_text(self, draft: Draft) -> None:
        all_user = draft.drawer != "both" and bool(draft.sources) and all(
            source.role is SourceRole.USER for source in draft.sources)
        optional = (draft.context, draft.not_applicable, draft.project, draft.sub_item)
        for text in (draft.content, *draft.terms, *draft.quotes, *filter(None, optional)):
            if "[已脱敏:" in text or any(f.kind == "secret" or not all_user
                                      for f in find_sensitive(text, self._redactor)):
                raise WriteRejected("secret")

    def redact_secrets(self, data: dict) -> dict:
        return self._redactor.redact_obj(data)

    def source_drawer(self, src: SourceRef) -> str | None:
        if src.kind == "material":
            row = self._conn.execute("SELECT drawer FROM materials WHERE id=?", (src.material_id,)).fetchone()
        else:
            row = self._conn.execute(
                "SELECT t.drawer FROM entries e JOIN sessions s ON e.session_id=s.id "
                "JOIN tasks t ON s.task_id=t.id WHERE e.id=? AND s.kind='task'", (src.entry_id,)).fetchone()
        return row[0] if row else None

    def check_drawer(self, drawer: str, sources: Sequence[SourceRef]) -> None:
        if any(scope is not None and scope != drawer for scope in map(self.source_drawer, sources)):
            raise WriteRejected("bad_role")

    def check_new_sources(self, sources: Sequence[SourceRef]) -> None:
        for src in sources:
            if src.kind == "entry":
                if self._entry_gone(src.entry_id):
                    raise WriteRejected("source_gone")
                if src.role is SourceRole.AGENT_CONFIRMED and src.confirm_entry_id is None:
                    raise WriteRejected("no_confirm")
                if src.confirm_entry_id is not None and self._entry_gone(src.confirm_entry_id):
                    raise WriteRejected("source_gone")
            elif src.kind == "material":
                if not self._material_live(src.material_id, src.chunk_id):
                    raise WriteRejected("source_gone")
            if self.source_blocked(src):
                raise WriteRejected("no_relearn")

    def _entry_gone(self, entry_id: int | None) -> bool:
        r = self._conn.execute("SELECT deleted FROM entries WHERE id=?", (entry_id,)).fetchone()
        return r is None or bool(r[0])

    def source_blocked(self, src: SourceRef) -> bool:
        if src.kind == "entry":
            rows = self._conn.execute(
                "SELECT char_start, char_end FROM no_relearn WHERE kind='entry' AND entry_id=?",
                (src.entry_id,)).fetchall()
            return any(self._overlap(src.char_start, src.char_end, a, b) for a, b in rows)
        # material
        rows = self._conn.execute(
            "SELECT char_start, char_end FROM no_relearn WHERE kind='material' AND fingerprint=? AND chunk_loc=?",
            (src.fingerprint, src.chunk_loc)).fetchall()
        if any(self._overlap(src.char_start, src.char_end, a, b) for a, b in rows):
            return True
        if src.fingerprint is not None and self._conn.execute(
                "SELECT 1 FROM learn_switches WHERE kind='material' AND key=?", (src.fingerprint,)).fetchone():
            return True
        path = self._material_path(src.material_id) if src.material_id is not None else None
        if path is not None:
            for (key,) in self._conn.execute("SELECT key FROM learn_switches WHERE kind='folder'"):
                if path.startswith(key):
                    return True
        return False

    @staticmethod
    def _overlap(a1: int, a2: int, b1: int, b2: int) -> bool:
        return a1 < b2 and b1 < a2
