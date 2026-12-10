"""通读与回改（第 4.4 节第 6 步"你通读"；第 5.5、5.6 节"随时纠正"；第 5.7 节）。

- 你说"第 N 条不对……"（correct）：模型只判断是哪一种（wrong / replace / drawer），怎么改由这里按规则做。
- "第 N 条归个人"（move）：改抽屉，记一行 drawer_changes。
- 你改完发回来的 Word（apply_file）：先认出文件里的档案编号，认不出就不是回改；每条改过的条目单独存成一份
  材料（只含这一条，抽屉跟着记录走），解析截断时不推断"删了"，生成以后已经变过的条目跳过。
- "看完了"（close）：先在一个事务里记下你的确认、把初稿改成 closing；速写、消息、考题几步各自做完各自记，
  中间崩溃由 resume_closing 接着做完，最后把初稿改成 closed、导入改成 done。

动手前一律先 current_of：纠正的是现在有效的那一条。请求编号带这一次操作的标识（review:<op_id>:<编号>:<步骤>），
同一句话重做不会写两次，第二次纠正是另一句话、另一个编号，照常生效。日志只记编号和个数，不记正文。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
from collections.abc import Awaitable, Callable
from pathlib import Path

from megent.aio import spawn
from megent.cards import Card
from megent.db import now_iso, transaction
from megent.distill.draft import DOC_MARKER, DraftRow, DraftWriter
from megent.distill.parse import Parsed, ParseFailed
from megent.drawers import log_drawer_change
from megent.i18n import available_langs, t
from megent.logs import log_event
from megent.materials.store import MaterialStore, Segment
from megent.memory.asklist import AskList
from megent.memory.sketch import Sketch
from megent.memory.store import (Draft, MemoryStore, Record, RecordStatus, SourceRef, SourceRole,
                                 WriteRejected)
from megent.memory.worker import Summaries
from megent.outbox import Notifier, OutgoingKind
from megent.prompts.templates import load
from megent.secrets.sensitive import find_sensitive

log = logging.getLogger("megent.distill.review")

REVIEW_SCHEMA = {"type": "object", "required": ["action"], "additionalProperties": False,
                 "properties": {"action": {"enum": ["wrong", "replace", "drawer"]},
                                "new_content": {"type": ["string", "null"], "maxLength": 300},
                                "drawer": {"enum": [None, "work", "personal", "both"]}}}
MARKER = re.compile(r"^〔(\d+\.\d+)〕\s*(.*)$", re.DOTALL)
DONE_CARD = "draft_done"
_ITEM_NO = re.compile(r"[0-9]+\.[0-9]+")
_SUMMARY_NO = re.compile(r"[0-9]+")
_DRAWERS = ("work", "personal", "both")
_GONE = (RecordStatus.DELETED, RecordStatus.SUPERSEDED)
_STEPS = ("sketch", "told", "exam")


async def _noop() -> None:
    return None


def _noop1(_run_id: str) -> None:
    return None


class _Skip(Exception):
    """这一条不改：在事务里抛出，连同已经存的材料一起回滚。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _marks() -> tuple[str, ...]:
    """条目正文末尾可能带的标记（猜的、有争议、抽屉名），两种界面语言的都认：文件可能是换语言之前生成的。"""
    out: set[str] = set()
    for lang in available_langs():
        out.add(t("profile.guess", lang=lang))
        out.add(t("profile.disputed", lang=lang))
        for d in _DRAWERS:
            out.add(t("profile.drawer", lang=lang, drawer=t(f"drawer.{d}", lang=lang)))
    return tuple(sorted({m.strip() for m in out if m.strip()}, key=len, reverse=True))


def _strip_marks(text: str, marks: tuple[str, ...]) -> str:
    s = text.strip()
    while True:
        for m in marks:
            if s.endswith(m):
                s = s[:-len(m)].rstrip()
                break
        else:
            return s


def _unchanged(body: str, original: str, marks: tuple[str, ...]) -> bool:
    if _strip_marks(body, marks) == original.strip():
        return True
    body = body.strip()
    return body.startswith(original) and _strip_marks(body[len(original):], marks) == ""


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


class ReviewService:
    def __init__(self, conn: sqlite3.Connection, memory: MemoryStore, drafts: DraftWriter, summaries: Summaries,
                 bg, notifier: Notifier, asklist: AskList, sketch: Sketch, materials: MaterialStore,
                 parse_one: Callable[[Path], Awaitable[Parsed | ParseFailed]],
                 on_closed: Callable[[], Awaitable[None]] = _noop,
                 on_run_done: Callable[[str], None] = _noop1) -> None:
        self._conn = conn
        self._memory = memory
        self._drafts = drafts
        self._summaries = summaries
        self._bg = bg
        self._notifier = notifier
        self._asklist = asklist
        self._sketch = sketch
        self._materials = materials
        self._parse_one = parse_one
        self._on_closed = on_closed
        self._on_run_done = on_run_done
        self._marks = _marks()
        self._finish_lock = asyncio.Lock()
        self.on_retry: Callable[[], None] | None = None
        self._background: set[asyncio.Task] = set()
        drafts.cards.on_answer(DONE_CARD, self._on_done_card, self._after_done_card)

    @property
    def _template(self):
        return load("review")

    # ---- 找条目 ----

    def resolve(self, number: str) -> str | None:
        """"3.2" → 打开着的初稿里的条目（没有就最近一份初稿或档案）；"2" → 最近一份小结里的第 2 条。"""
        n = number.strip()
        if _ITEM_NO.fullmatch(n):
            row = self._drafts.open_draft() or self._latest_draft()
            return self._drafts.item_record(row.id, n) if row is not None else None
        if _SUMMARY_NO.fullmatch(n):
            return self._summaries.resolve(int(n))
        return None

    def has_open_draft(self) -> bool:
        return self._drafts.open_draft() is not None

    def _latest_draft(self) -> DraftRow | None:
        r = self._conn.execute("SELECT id FROM drafts ORDER BY created_at DESC, rowid DESC LIMIT 1").fetchone()
        return self._drafts.get(r[0]) if r else None

    def _current(self, record_id: str | None) -> Record | None:
        """现在有效的那一条；已经删掉、被取代又没有后继的，算找不到。"""
        if record_id is None:
            return None
        try:
            rec = self._memory.current_of(record_id)
        except KeyError:
            return None
        return None if rec.status in _GONE else rec

    # ---- 你说"第 N 条不对……" ----

    async def correct(self, number: str, rest: str, entry_id: int, entry_text: str, op_id: str) -> str:
        ref = f"review:{op_id}:{number}"
        sent = self._sent_key(ref)
        if sent is not None:
            return sent
        rec = self._current(self.resolve(number))
        if rec is None:
            return await self._reply_once(ref, "memory.no_such_item", {"n": number})
        system, user = self._template.render(item=rec.content, feedback=entry_text)
        data, _ = await self._bg.complete_json("review", self._template.version, system, user, REVIEW_SCHEMA)
        sent = self._sent_key(ref)
        if sent is not None:            # 同一句话重做：上一次已经改完、回过了
            return sent
        current = self._current(self.resolve(number))
        if current is None or (current.id, current.version) != (rec.id, rec.version):
            return await self._reply_once(ref, "memory.no_such_item", {"n": number})
        action = data["action"]
        new_content = (data.get("new_content") or "").strip()
        rest = rest.strip()
        start = entry_text.find(rest) if rest else -1
        if action == "replace" and new_content and start >= 0:
            src = SourceRef(kind="entry", role=SourceRole.USER, char_start=start, char_end=start + len(rest),
                            entry_id=entry_id)
            oids = self._commit(ref, "memory.fixed", {"n": number},
                                lambda: self._supersede(rec, self._successor(rec, new_content, src, rest), ref))
            if oids is not None:
                return await self._announce("memory.fixed", oids)
            # 写入检查挡下了新说法：照"说错了"处理
        elif action == "drawer":
            from megent.drawers import Drawer
            raw_target = data.get("drawer")
            try:
                target = str(Drawer.parse(raw_target)) if isinstance(raw_target, str) else None
            except ValueError:
                target = None
            params = {"n": number, "drawer": t(f"drawer.{target}")} if target in _DRAWERS else {}
            oids = (self._commit(ref, "memory.moved", params,
                                 lambda: self._move_rec(rec, target, "review", ref))
                    if target in _DRAWERS else None)
            if oids is None:
                return await self._reply_once(ref, "memory.no_such_item", {"n": number})
            return await self._announce("memory.moved", oids)
        oids = self._commit(ref, "memory.disabled", {"n": number}, lambda: self._disable(rec, number, ref))
        return await self._announce("memory.disabled", oids or [])   # 停用不改内容，不过写入检查

    # ---- "第 N 条归个人" ----

    async def move(self, number: str, drawer: str, via: str) -> bool:
        if drawer not in _DRAWERS:
            return False
        rec = self._current(self.resolve(number))
        if rec is None:
            return False
        oids = self._commit(None, "memory.moved", {"n": number, "drawer": t(f"drawer.{drawer}")},
                            lambda: self._move_rec(rec, drawer, via, f"review:move:{rec.id}:{rec.version}"))
        if oids is None:
            return False
        await self._announce("memory.moved", oids)
        return True

    # ---- 你改完发回来的 Word ----

    async def apply_file(self, path: Path) -> tuple[int, int, int] | None:
        parsed = await self._parse_one(path)
        if isinstance(parsed, ParseFailed) and parsed.error == "sandbox unavailable":
            raise OSError("review parser unavailable")
        if not isinstance(parsed, Parsed):
            log_event(log, "review.file_unreadable")
            return None
        body = [s for s in parsed.segments if s.role == "body"]
        row = None
        for s in body:
            m = DOC_MARKER.match(s.text.strip())
            if m is not None and (row := self._drafts.get(m.group(1))) is not None:
                break
        if row is None:              # 普通的合同、报告：不是回改
            return None
        file_sha = parsed.snapshot.fingerprint if parsed.snapshot is not None else _file_sha256(path)
        op = f"review:file:{file_sha}"
        seen: dict[str, str] = {}
        for s in body:
            m = MARKER.match(s.text.strip())
            if m is not None and m.group(1) not in seen:
                seen[m.group(1)] = m.group(2)
        items = self._conn.execute("SELECT number, record_id, record_version, text FROM draft_items "
                                   "WHERE draft_id=? ORDER BY rowid", (row.id,)).fetchall()
        changed = removed = kept = skipped = 0
        for number, record_id, version, text in items:
            ip = f"{op}:{number}"
            # 同一份文件第二次（或崩溃后重做）：上一次已经改过的照旧算
            if self._memory.request_result(f"{ip}:new") is not None:
                changed += 1
                continue
            if self._memory.request_result(f"{ip}:disable") is not None:
                removed += 1
                continue
            got = seen.get(number)
            if got is None and parsed.truncated:     # 截断后看不见的可能只是没读到
                continue
            if got is not None and _unchanged(got, text, self._marks):
                kept += 1
                continue
            try:
                rec0 = self._memory.get(record_id)
            except KeyError:
                rec0 = None
            cur = self._current(record_id)
            if rec0 is None or rec0.version != version or cur is None:
                kept += 1                            # 生成以后已经变过（比如在对话里纠正过）
                skipped += 1
                continue
            new_text = _strip_marks(got, self._marks) if got is not None else ""
            if not new_text:
                with transaction(self._conn):
                    self._disable(cur, number, ip)
                removed += 1
                continue
            reason = self._apply_edit(row, number, cur, new_text, file_sha, ip)
            if reason is None:
                changed += 1
            else:
                kept += 1
                skipped += 1
                log_event(log, "review.item_skipped", draft_id=row.id, number=number, reason=reason)
        await self._notifier.say(None, OutgoingKind.TEXT, {
            "text_key": "review.file_applied", "params": {"changed": changed, "removed": removed, "kept": kept}})
        log_event(log, "review.file_applied", draft_id=row.id, changed=changed, removed=removed, kept=kept,
                  skipped=skipped, truncated=parsed.truncated)
        return changed, removed, kept

    def _apply_edit(self, row: DraftRow, number: str, cur: Record, new_text: str, file_sha: str,
                    ip: str) -> str | None:
        """改过的一条：单独存成一份材料，新记录以它为来源、取代旧的。返回 None 表示改了，否则是没改的原因。"""
        if find_sensitive(new_text, self._notifier.redactor):
            return "sensitive"
        drawer = "work" if cur.drawer == "both" else cur.drawer
        fp = hashlib.sha256(f"{file_sha}:{number}".encode()).hexdigest()
        try:
            with transaction(self._conn):
                res = self._materials.add(
                    rel_path=f"@review/{row.id}/{number}", source_no=None, drawer=drawer, author_class="user",
                    kind="review", fingerprint=fp, size=len(new_text.encode()), meta={"modified": now_iso()},
                    segments=[Segment(loc="p1", role="body", text=new_text, author="user")])
                chunks = self._materials.chunks(res.material_id)
                if res.paused or not chunks:
                    raise _Skip("paused")
                c = chunks[0]
                src = SourceRef(kind="material", role=SourceRole.USER_MATERIAL, char_start=0,
                                char_end=len(c.text), material_id=res.material_id, chunk_id=c.id,
                                chunk_loc=c.loc, fingerprint=fp)
                self._supersede(cur, self._successor(cur, new_text, src, c.text), ip)
        except _Skip as e:
            return e.reason
        except WriteRejected as e:
            return e.reason
        return None

    # ---- "看完了" ----

    async def close(self) -> None:
        row = self._drafts.open_draft()
        if row is None:
            # 再说一次"看完了"：上次没做完的接着做
            for draft_id in self._closing_ids():
                await self._finish(draft_id)
            return
        with transaction(self._conn):
            voided = self._accept(row)
        if voided is not None:
            try:
                await asyncio.wait_for(self._drafts.cards.push(
                    "card.updated", {"card_id": voided, "status": "void", "answered_via": None}),
                    self._notifier.push_timeout_s)
            except Exception as e:          # 推送出错只记日志：客户端下次打开会重新读
                log_event(log, "review.push_failed", error_type=type(e).__name__)
        await self._finish(row.id)

    async def resume_closing(self) -> int:
        """启动时（和之后重试时）：把所有 closing 的初稿做完。某一份出错不挡其余的，做完再把第一个错抛出去。"""
        done = 0
        first: Exception | None = None
        for draft_id in self._closing_ids():
            try:
                if await self._finish(draft_id):
                    done += 1
            except Exception as e:
                log_event(log, "review.finish_failed", draft_id=draft_id, error_type=type(e).__name__)
                first = first or e
        if first is not None:
            raise first
        return done

    def _closing_ids(self) -> list[str]:
        return [r[0] for r in self._conn.execute(
            "SELECT id FROM drafts WHERE status='closing' ORDER BY created_at, rowid")]

    def _accept(self, row: DraftRow) -> str | None:
        """第 1 步（调用方的事务里，同步）：记下你的确认，初稿改成 closing。返回顺手作废的"看完了"卡编号。"""
        st = self._conn.execute("SELECT status FROM drafts WHERE id=?", (row.id,)).fetchone()
        if st is None or st[0] != "open":
            return None
        accepted = guesses = 0
        items = self._conn.execute("SELECT number, record_id, text FROM draft_items WHERE draft_id=? "
                                   "ORDER BY rowid", (row.id,)).fetchall()
        for number, record_id, text in items:
            try:
                cur = self._memory.current_of(record_id)
            except KeyError:
                continue
            if cur.id != record_id:          # 这次通读里改过：新记录本来就是你确认的
                continue
            if cur.status is RecordStatus.ACTIVE and cur.content == text:
                if not cur.confirmed:
                    self._memory.update(f"close:{row.id}:{number}", cur.id, cur.version, {"confirmed": True},
                                        "review_accepted")
                accepted += 1
            elif cur.status is RecordStatus.GUESS:
                self._asklist.add(block=cur.block, drawer=cur.drawer, origin="guess", seed=f"我猜：{cur.content}",
                                  sub_item=cur.sub_item, record_id=cur.id)
                guesses += 1
        finish = {"accepted": accepted, "guesses": guesses, "done": []}
        self._conn.execute("UPDATE drafts SET status='closing', finish=? WHERE id=? AND status='open'",
                           (json.dumps(finish), row.id))
        voided = None
        if row.card_id is not None:
            cur_card = self._conn.execute("UPDATE cards SET status='void' WHERE id=? AND status='open'",
                                          (row.card_id,))
            voided = row.card_id if cur_card.rowcount else None
        log_event(log, "review.accepted", draft_id=row.id, accepted=accepted, guesses=guesses)
        return voided

    async def _finish(self, draft_id: str) -> bool:
        """第 2 步：速写 → 消息 → 考题 → closed。每做完一步记进 finish.done，已经做过的跳过。"""
        async with self._finish_lock:
            r = self._conn.execute("SELECT status, finish, run_id FROM drafts WHERE id=?", (draft_id,)).fetchone()
            if r is None or r[0] != "closing":
                return False
            finish = json.loads(r[1] or "{}")
            finish.setdefault("done", [])
            run_id = r[2]
            if "sketch" not in finish["done"]:
                await self._sketch.regenerate()
                with transaction(self._conn):
                    self._mark(draft_id, finish, "sketch")
            if "told" not in finish["done"]:
                with transaction(self._conn):
                    oid = self._notifier.enqueue(None, OutgoingKind.TEXT, {
                        "text_key": "review.closed",
                        "params": {"accepted": finish.get("accepted", 0), "guesses": finish.get("guesses", 0)}})
                    self._mark(draft_id, finish, "told")
                await self._notifier.announce(oid)
            if "exam" not in finish["done"]:
                await self._on_closed()
                with transaction(self._conn):
                    self._mark(draft_id, finish, "exam")
            with transaction(self._conn):
                self._conn.execute("UPDATE drafts SET status='closed', finish=? WHERE id=? AND status='closing'",
                                   (json.dumps(finish), draft_id))
                if run_id is not None:
                    self._on_run_done(run_id)
            log_event(log, "review.closed", draft_id=draft_id, run_id=run_id)
            return True

    def _mark(self, draft_id: str, finish: dict, step: str) -> None:
        if step not in finish["done"]:
            finish["done"].append(step)
        self._conn.execute("UPDATE drafts SET finish=? WHERE id=?", (json.dumps(finish), draft_id))

    # "看完了"卡：作答的同一个事务里记下确认；提交之后在后台做后续几步（出错留着，resume_closing 再做）
    def _on_done_card(self, card: Card, option_id: str) -> list[int]:
        row = self._drafts.get(str(card.data.get("draft_id") or ""))
        if row is not None and row.status == "open":
            self._accept(row)
        return []

    def _after_done_card(self, card: Card, option_id: str) -> None:
        draft_id = str(card.data.get("draft_id") or "")
        if not draft_id:
            return
        task = spawn(self._finish_logged(draft_id), what="review_finish")
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _finish_logged(self, draft_id: str) -> None:
        try:
            await self._finish(draft_id)
        except Exception as e:
            log_event(log, "review.finish_failed", draft_id=draft_id, error_type=type(e).__name__)
            if self.on_retry is not None:
                self.on_retry()

    # ---- 写入（都在调用方的事务里，同步）----

    def _successor(self, cur: Record, content: str, src: SourceRef, quote: str) -> Draft:
        """取代 cur 的新记录：你给的新说法，块、小项、抽屉照旧，你确认过。"""
        return Draft(type=cur.type, content=content, drawer=cur.drawer, block=cur.block, sources=(src,),
                     quotes=(quote,), sub_item=cur.sub_item, project=cur.project, tag=cur.tag,
                     status=RecordStatus.ACTIVE, confirmed=True, context=cur.context,
                     not_applicable=cur.not_applicable, terms=cur.terms, supersedes=cur.id)

    def _supersede(self, cur: Record, draft: Draft, pfx: str) -> None:
        self._memory.create(f"{pfx}:new", draft)
        r = self._memory.update(f"{pfx}:valid_to", cur.id, cur.version, {"valid_to": now_iso()[:10]}, "corrected")
        self._memory.set_status(f"{pfx}:supersede", cur.id, r.version, RecordStatus.SUPERSEDED, "corrected")
        self._asklist.void_for_record(cur.id)

    def _disable(self, cur: Record, number: str, pfx: str) -> None:
        if cur.status is not RecordStatus.DISABLED:
            self._memory.set_status(f"{pfx}:disable", cur.id, cur.version, RecordStatus.DISABLED, "review_wrong")
            self._asklist.void_for_record(cur.id)
        self._asklist.add(block=cur.block, drawer=cur.drawer, origin="wrong", sub_item=cur.sub_item,
                          record_id=cur.id, seed=f"第 {number} 条说错了，正确的是什么")

    def _move_rec(self, cur: Record, drawer: str, via: str, pfx: str) -> None:
        if cur.drawer == drawer:
            return
        self._memory.update(f"{pfx}:drawer", cur.id, cur.version, {"drawer": drawer}, "moved")
        log_drawer_change(self._conn, "record", cur.id, cur.drawer, drawer, via)

    # ---- 回复 ----

    def _commit(self, ref: str | None, key: str, params: dict, write: Callable[[], None]) -> list[int] | None:
        """写入和回复在同一个事务里：重做时看得出上次已经做完。写入检查挡下返回 None（什么都不留）。"""
        try:
            with transaction(self._conn):
                write()
                return [self._enqueue_reply(ref, key, params)]
        except WriteRejected as e:
            log_event(log, "review.write_rejected", reason=e.reason)
            return None

    def _enqueue_reply(self, ref: str | None, key: str, params: dict) -> int:
        body: dict = {"text_key": key, "params": params}
        if ref is not None:
            body["op_ref"] = ref
        return self._notifier.enqueue(None, OutgoingKind.TEXT, body)

    def _sent_key(self, ref: str) -> str | None:
        r = self._conn.execute("SELECT json_extract(body, '$.text_key') FROM outgoing "
                               "WHERE json_extract(body, '$.op_ref') = ? ORDER BY id DESC LIMIT 1",
                               (ref,)).fetchone()
        return r[0] if r else None

    async def _reply_once(self, ref: str, key: str, params: dict) -> str:
        sent = self._sent_key(ref)
        if sent is not None:
            return sent
        with transaction(self._conn):
            oid = self._enqueue_reply(ref, key, params)
        return await self._announce(key, [oid])

    async def _announce(self, key: str, oids: list[int]) -> str:
        for oid in oids:
            await self._notifier.announce(oid)
        return key
