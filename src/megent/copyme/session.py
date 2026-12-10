"""“复制我”（第 05 章；第 7.12 节；附录 H“'复制我'怎么跑”）。

控制服务自己的一问一答循环：不建任务、不起 agent。每回答一题就当场提取，再出下一题。
- 状态只有 copyme_state 一行；start / end 各把 generation 加一。模型回来以后、写任何东西之前，
  在同一个事务里核对 active、session_id、generation，对不上就什么都不写（迟到的结果丢掉）。
- 你说的每一句第一次处理时记一行 copyme_turns（当时在等的题、generation、要做的事、提取作业），
  重放时一律照这一行做，做完的步骤（steps）跳过。
- 日志只记编号、种类和数字，不记正文。
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from megent.cards import CardOption, CardService
from megent.db import now_iso, transaction
from megent.distill.authorship import assign_authors
from megent.distill.parse import Parsed, ParseFailed
from megent.drawers import resolve_task_drawer
from megent.exam.holdout import ExamBank
from megent.history.store import EntryKind, HistoryStore
from megent.i18n import command_matches, t
from megent.logs import log_event
from megent.materials.store import MaterialStore, fingerprint_of
from megent.memory.asklist import LATER_DAYS, AskItem, AskList, AskPicker, Question
from megent.memory.blocks import BLOCKS
from megent.memory.extract import Extractor, items_from_chunks, items_from_entries
from megent.memory.recall import Recall
from megent.memory.sketch import Sketch
from megent.memory.store import SEARCHABLE, MemoryStore, Record, RecordStatus
from megent.memory.worker import UNDO_CARD, Summaries
from megent.outbox import Notifier, OutgoingKind
from megent.personas import DEFAULT_PERSONA, PersonaStore, who_label
from megent.prompts.templates import load

log = logging.getLogger("megent.copyme")

IDLE_S = 600
MAX_PICK_TRIES = 5
TEACH_HINTS = ("以后", "记住", "from now on", "remember")
COPYME_ASK_SCHEMA = {"type": "object", "required": ["decision"], "additionalProperties": False,
    "properties": {"decision": {"enum": ["ask", "guess", "skip_known", "skip_same"]},
                   "question": {"type": ["string", "null"], "maxLength": 300},
                   "known_ids": {"type": "array", "items": {"type": "string"}},
                   "same_as": {"type": ["string", "null"]}}}

MEMORY_HITS = 8
MATERIAL_HITS = 5
RELATED_HITS = 10
RECENT_MAX = 10
_ALL = ("work", "personal")


def _has_teach_hint(text: str) -> bool:
    low = (text or "").casefold()
    return any(h.casefold() in low for h in TEACH_HINTS)


def _search_drawers(drawer: str) -> tuple[str, ...]:
    return _ALL if drawer == "both" else (drawer,)


@dataclass(frozen=True)
class _State:
    session_id: str | None
    active: bool
    last_activity: float
    question_id: str | None
    generation: int
    persona_id: str = DEFAULT_PERSONA


@dataclass(frozen=True)
class _Turn:
    op_id: str
    entry_id: int
    generation: int
    question_id: str | None
    action: str
    job_ids: tuple[str, ...]
    steps: frozenset[str]
    persona_id: str = DEFAULT_PERSONA


class CopyMe:
    def __init__(self, conn: sqlite3.Connection, *, history: HistoryStore, memory: MemoryStore, recall: Recall,
                 picker: AskPicker, asklist: AskList, extractor: Extractor, materials: MaterialStore,
                 sketch: Sketch, summaries: Summaries, notifier: Notifier, cards: CardService, bg, settings,
                 exam: ExamBank, parse_one: Callable[[Path], Awaitable[Parsed | ParseFailed]],
                 push: Callable[[str, dict], Awaitable[None]], clock: Callable[[], float] = time.time) -> None:
        self._conn = conn
        self._history = history
        self._memory = memory
        self._recall = recall
        self._picker = picker
        self._asklist = asklist
        self._extractor = extractor
        self._materials = materials
        self._sketch = sketch
        self._summaries = summaries
        self._notifier = notifier
        self._cards = cards
        self._bg = bg
        self._settings = settings
        self._exam = exam
        self._parse_one = parse_one
        self._push = push
        self._clock = clock
        self._lock = asyncio.Lock()

    @property
    def _template(self):
        return load("copyme_ask")

    # ---- 状态 ----

    def _state(self) -> _State:
        r = self._conn.execute("SELECT session_id, active, last_activity_at, question_id, generation, persona_id "
                               "FROM copyme_state WHERE id=1").fetchone()
        return _State(r[0], bool(r[1]), float(r[2]) if r[2] is not None else 0.0, r[3], int(r[4]),
                      r[5] or DEFAULT_PERSONA)

    def active(self) -> bool:
        return self._state().active

    def active_persona(self) -> str | None:
        st = self._state()
        return st.persona_id if st.active else None

    def session_id(self) -> str | None:
        st = self._state()
        return st.session_id if st.active else None

    def _current(self, session: str | None, gen: int) -> bool:
        st = self._state()
        return session is not None and st.active and st.session_id == session and st.generation == gen

    def _owner(self, session: str) -> str:
        r = self._conn.execute("SELECT task_id FROM sessions WHERE id=?", (session,)).fetchone()
        return r[0]

    def _touch(self) -> None:
        self._conn.execute("UPDATE copyme_state SET last_activity_at=? WHERE id=1 AND active=1", (self._clock(),))

    def _release_pending(self, keep: str | None = None) -> None:
        """在等的那题不再等了：问题本身保持 asked，待问状态改回 open，下次可以再问。调用方开事务。"""
        qid = self._state().question_id
        if qid is None or qid == keep:
            return
        r = self._conn.execute("SELECT ask_item_id, status FROM questions WHERE id=?", (qid,)).fetchone()
        if r is not None and r[1] == "asked":
            self._asklist.set_status(r[0], "open")

    @staticmethod
    def _uncancel_if_stale(stale: bool) -> bool:
        """end 取消了还在等的调用：generation 已经变了就当作正常结束。"""
        if not stale:
            return False
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            task.uncancel()
        return True

    # ---- 开始 ----

    async def start(self, via: str, persona_id: str = DEFAULT_PERSONA) -> None:
        if self._settings.get("system.quarantine"):      # 从快照恢复的隔离期间不开"复制我"（第 2.5 节）
            raise RuntimeError("quarantine")
        cur = self._state()
        if cur.active and cur.persona_id != persona_id:
            await self.end("switched")
        async with self._lock:
            with transaction(self._conn):
                st = self._state()
                if st.active and st.persona_id == persona_id:
                    if st.question_id is not None or self._conn.execute(
                        "SELECT 1 FROM outgoing WHERE task_id=? AND json_extract(body, '$.text_key')='copyme.no_more'",
                        (self._owner(st.session_id),)).fetchone():
                        return
                    session, gen, oid = st.session_id, st.generation, None
                else:
                    if st.active:
                        self._release_pending()
                    owner = "cm_" + uuid.uuid4().hex[:12]
                    session = self._history.new_session(owner, kind="copy_me")
                    now = now_iso()
                    gen = st.generation + 1
                    self._conn.execute(
                        "INSERT INTO copyme_sessions (owner, persona_id, started_at) VALUES (?,?,?)",
                        (owner, persona_id, now))
                    self._conn.execute(
                        "UPDATE copyme_state SET session_id=?, active=1, started_at=?, last_activity_at=?, "
                        "question_id=NULL, generation=?, persona_id=? WHERE id=1",
                        (session, now, self._clock(), gen, persona_id))
                    oid = self._notifier.enqueue(owner, OutgoingKind.TEXT, {"text_key": "copyme.started", "params": {}})
            if oid is not None:
                log_event(log, "copyme.started", session=session, via=via, persona=persona_id)
                await self._notifier.announce(oid)
                await self._push("home.changed", {})
            await self._next_question(session, gen)

    # ---- 出题 ----

    def _session_records(self, session: str) -> list[Record]:
        """这次会话里所有 copyme 作业新记的、还在用的记录，按记下的先后。"""
        ids: list[str] = []
        for (res,) in self._conn.execute(
                "SELECT result FROM extraction_jobs WHERE kind='copyme' AND ref=? AND state='done' "
                "AND result IS NOT NULL ORDER BY created_at, rowid", (session,)):
            for rid in json.loads(res).get("created", []):
                if rid not in ids:
                    ids.append(rid)
        by_id = {r.id: r for r in self._memory.get_many(ids)}
        return [by_id[i] for i in ids if i in by_id and by_id[i].status in SEARCHABLE]

    def _lookup(self, item: AskItem, persona: str = DEFAULT_PERSONA) -> tuple[list[Record], list, list[Question]]:
        hits: dict[str, Record] = {}
        mats: dict[int, object] = {}
        for d in _search_drawers(item.drawer):
            for r in self._recall.memory_hits(d, [item.seed], limit=MEMORY_HITS, persona=persona):
                hits.setdefault(r.id, r)
            for h in self._materials.search([item.seed], d, limit=MATERIAL_HITS, persona=persona):
                mats.setdefault(h.chunk_id, h)
        return list(hits.values()), list(mats.values()), self._picker.similar_questions(item.seed, persona=persona)

    def _render(self, item: AskItem, hits, mats, similar, recent: list[Record],
                persona: str = DEFAULT_PERSONA) -> tuple[str, str]:
        # 给模型看的固定格式，不是界面文字
        lines = [f"待问：块 {item.block}，小项 {item.sub_item or '（无）'}，来路 {item.origin}，抽屉 {item.drawer}",
                 f"线索：{item.seed}", "查到的记忆："]
        lines += [f"[{r.id}] {r.status} {r.content}" for r in hits] or ["（无）"]
        lines.append("查到的材料：")
        lines += [f"[c{h.chunk_id}] {Path(h.rel_path).name}：{h.text}" for h in mats] or ["（无）"]
        lines.append("这次“复制我”里刚记下的：")
        lines += [f"[{r.id}] {r.content}" for r in recent] or ["（无）"]
        asked = "\n".join(f"[{q.id}] {q.text}" for q in similar) or "（无）"
        return self._template.render(context="\n".join(lines), asked=asked, who=who_label(self._conn, persona))

    def _mark_step(self, op_id: str | None, step: str) -> None:
        """记一步做完了。调用方开事务，和这一步的写入一起提交。"""
        if op_id is None:
            return
        r = self._conn.execute("SELECT steps FROM copyme_turns WHERE op_id=?", (op_id,)).fetchone()
        if r is None:
            return
        steps = json.loads(r[0])
        if step not in steps:
            steps.append(step)
            self._conn.execute("UPDATE copyme_turns SET steps=? WHERE op_id=?", (json.dumps(steps), op_id))

    def _candidates(self, prefer: list[str], persona: str = DEFAULT_PERSONA) -> list[AskItem]:
        items = self._picker.candidates(persona=persona)
        first: list[AskItem] = []
        for aid in prefer:
            try:
                it = self._asklist.get(aid)
            except KeyError:
                continue
            if it.status == "open" and it.persona_id == persona and all(f.id != it.id for f in first):
                first.append(it)
        ids = {f.id for f in first}
        return first + [i for i in items if i.id not in ids]

    async def _next_question(self, session: str | None, gen: int, prefer: list[str] | None = None,
                             op_id: str | None = None) -> None:
        if not self._current(session, gen):
            with transaction(self._conn):
                self._mark_step(op_id, "next_asked")
            return
        persona = self._state().persona_id
        try:
            self._picker.ensure_empty_items(persona=persona)
        except TypeError:
            self._picker.ensure_empty_items()
        recent = self._session_records(session)[-RECENT_MAX:]
        for item in self._candidates(prefer or [], persona=persona)[:MAX_PICK_TRIES]:
            hits, mats, similar = self._lookup(item, persona=persona)
            system, user = self._render(item, hits, mats, similar, recent, persona=persona)
            epoch = self._conn.execute("SELECT n FROM forget_epoch WHERE id=1").fetchone()[0]
            try:
                data, res = await self._bg.complete_json(f"copyme:{session}", self._template.version, system,
                                                         user, COPYME_ASK_SCHEMA)
            except asyncio.CancelledError:
                if self._uncancel_if_stale(not self._current(session, gen)):
                    return
                raise
            if self._conn.execute("SELECT n FROM forget_epoch WHERE id=1").fetchone()[0] != epoch:
                break
            decision = data.get("decision")
            if decision == "skip_known":
                known = data.get("known_ids") or []
                active_ids = {r.id for r in hits if r.status is RecordStatus.ACTIVE}
                if known and all(k in active_ids for k in known):
                    with transaction(self._conn):
                        if not self._current(session, gen):
                            return
                        self._asklist.set_status(item.id, "answered")
                    log_event(log, "copyme.skip_known", ask_id=item.id)
                    continue
            elif decision == "skip_same":
                same = {q.id: q for q in similar}.get(data.get("same_as") or "")
                if same is not None:
                    with transaction(self._conn):
                        if not self._current(session, gen):
                            return
                        after = None
                        if same.status == "later":
                            after = (datetime.now(timezone.utc) + timedelta(days=LATER_DAYS)).isoformat(
                                timespec="milliseconds").replace("+00:00", "Z")
                        self._asklist.set_status(item.id, same.status, after)
                    log_event(log, "copyme.skip_same", ask_id=item.id, same_as=same.id)
                    continue
            question = self._history.redactor.redact((data.get("question") or "").strip()).text
            if not question:
                continue
            oid = None
            with transaction(self._conn):
                if self._current(session, gen):
                    owner = self._owner(session)
                    eid = self._history.append(
                        session, EntryKind.MODEL_TEXT,
                        {"text": question, "slot": "background", "provider": res.provider, "model": res.model,
                         "prompt_version": self._template.version}, role="assistant")
                    oid = self._notifier.enqueue(owner, OutgoingKind.TEXT, {"text": question})
                    known_ids = {r.id for r in [*hits, *recent]}
                    known_ids.update(item.related_ids)
                    if item.record_id is not None:
                        known_ids.add(item.record_id)
                    qid = self._picker.record_question(
                        item.id, session, eid, question, record_ids=tuple(sorted(known_ids)),
                        material_ids=tuple(sorted({h.material_id for h in mats})),
                        question_ids=tuple(q.id for q in similar), outgoing_id=oid)
                    self._release_pending(keep=qid)
                    self._conn.execute("UPDATE copyme_state SET question_id=? WHERE id=1", (qid,))
                    log_event(log, "copyme.asked", question_id=qid, ask_id=item.id, decision=decision)
                self._mark_step(op_id, "next_asked")
            if oid is not None:
                await self._notifier.announce(oid)
            return
        oid = None
        with transaction(self._conn):
            if self._current(session, gen):
                self._release_pending()
                self._conn.execute("UPDATE copyme_state SET question_id=NULL WHERE id=1")
                oid = self._notifier.enqueue(self._owner(session), OutgoingKind.TEXT,
                                             {"text_key": "copyme.no_more", "params": {}})
            self._mark_step(op_id, "next_asked")
        if oid is not None:
            await self._notifier.announce(oid)

    # ---- 你说的话 ----

    def _turn(self, op_id: str) -> _Turn | None:
        r = self._conn.execute("SELECT op_id, entry_id, generation, question_id, action, job_ids, steps, persona_id "
                               "FROM copyme_turns WHERE op_id=?", (op_id,)).fetchone()
        if r is None:
            return None
        return _Turn(r[0], r[1], r[2], r[3], r[4], tuple(json.loads(r[5])), frozenset(json.loads(r[6])),
                     r[7] or DEFAULT_PERSONA)

    def _job_result(self, job_id: str) -> dict:
        r = self._conn.execute("SELECT state, result FROM extraction_jobs WHERE id=?", (job_id,)).fetchone()
        if r is None or r[0] != "done" or r[1] is None:
            return {}
        return json.loads(r[1])

    def _question_status(self, qid: str | None) -> str | None:
        if qid is None:
            return None
        r = self._conn.execute("SELECT status FROM questions WHERE id=?", (qid,)).fetchone()
        return r[0] if r else None

    def _related(self, drawers: tuple[str, ...], texts: list[str], *, persona: str = DEFAULT_PERSONA) -> list[Record]:
        seen: dict[str, Record] = {}
        queries = [x for x in texts if x and x.strip()]
        if not queries:
            return []
        for d in drawers:
            for r in self._recall.memory_hits(d, queries, limit=RELATED_HITS, persona=persona):
                seen.setdefault(r.id, r)
        return list(seen.values())

    async def on_message(self, text: str, files: list[Path], channel: str, entry_id: int,
                         op_id: str | None = None) -> None:
        """路由（Task 27）已经把这句话记进"复制我"的会话，entry_id 就是它；op_id 是路由的 op:<id>，没给时用 e:<entry_id>。"""
        op = op_id or f"e:{entry_id}"
        files = [Path(f) for f in files]
        async with self._lock:
            with transaction(self._conn):
                turn = self._turn(op)
                st = self._state()
                if turn is None:
                    if not st.active:
                        log_event(log, "copyme.message_while_inactive", entry_id=entry_id)
                        return
                    self._touch()
                    action = self._action(text, files, st.question_id)
                    jobs: list[str] = []
                    if action == "files":
                        jobs = [self._extractor.new_job("copyme", st.session_id) for _ in files]
                    elif action in ("answer", "teach"):
                        jobs = [self._extractor.new_job("copyme", st.session_id)]
                    self._conn.execute(
                        "INSERT INTO copyme_turns (op_id, entry_id, generation, question_id, action, job_ids, "
                        "steps, created_at, persona_id) VALUES (?,?,?,?,?,?,?,?,?)",
                        (op, entry_id, st.generation, st.question_id if action in ("skip", "later", "answer")
                         else None, action, json.dumps(jobs), "[]", now_iso(), st.persona_id))
                    turn = self._turn(op)
                    log_event(log, "copyme.turn", op_id=op, action=action, files=len(files))
                else:
                    self._touch()
            await self._run_turn(turn, text, files, channel)

    @staticmethod
    def _action(text: str, files: list[Path], question_id: str | None) -> str:
        if command_matches("cmd.end", text):
            return "end"
        if files:
            return "files"
        if command_matches("cmd.skip", text):
            return "skip"
        if command_matches("cmd.later", text):
            return "later"
        return "answer" if question_id is not None else "teach"

    async def _run_turn(self, turn: _Turn, text: str, files: list[Path], channel: str) -> None:
        st = self._state()
        live = st.active and st.generation == turn.generation
        session = st.session_id if live else None
        gen = turn.generation
        op = turn.op_id
        if turn.action == "end":
            if live:
                await self.end("user")
            return
        if turn.action in ("skip", "later"):
            if "extracted" not in turn.steps:
                with transaction(self._conn):
                    # 你说了跳过 / 以后再问：这是你的意思，会话已经结束或重开了也照做
                    if self._question_status(turn.question_id) == "asked":
                        self._picker.answer(turn.question_id, "skipped" if turn.action == "skip" else "later")
                    self._mark_step(op, "extracted")
            if "next_asked" not in turn.steps:
                await self._next_question(session, gen, op_id=op)
            return
        if turn.action == "files":
            for i, (path, job) in enumerate(zip(files, turn.job_ids)):
                if f"file:{i}" in turn.steps or not live:
                    continue
                try:
                    await self._learn_file(i, path, job, session, gen, text, op, persona=turn.persona_id)
                except asyncio.CancelledError:
                    if self._uncancel_if_stale(not self._current(session, gen)):
                        return
                    raise
            if "next_asked" not in turn.steps:
                await self._next_question(session, gen, op_id=op)
            return
        # answer / teach
        job = turn.job_ids[0]
        if "extracted" not in turn.steps:
            if live:
                try:
                    await self._extract_turn(turn, job, session, text)
                except asyncio.CancelledError:
                    if self._uncancel_if_stale(not self._current(session, gen)):
                        return
                    raise
            with transaction(self._conn):
                if (turn.action == "answer" and self._current(session, gen)
                        and self._question_status(turn.question_id) == "asked"):
                    self._picker.answer(turn.question_id, "answered")
                self._mark_step(op, "extracted")
        result = self._job_result(job)
        if "replied" not in turn.steps:
            await self._reply_taught(op, session, gen, text, result.get("created", []))
        if "next_asked" not in turn.steps:
            prefer = []
            for aid in result.get("asked", []):
                try:
                    if self._asklist.get(aid).origin == "said_vs_did":
                        prefer.append(aid)
                except KeyError:
                    pass
            await self._next_question(session, gen, prefer=prefer, op_id=op)

    def _persona_names(self, persona: str) -> list[str] | None:
        if persona == DEFAULT_PERSONA:
            return None
        try:
            return [PersonaStore(self._conn).get(persona).name]
        except Exception:
            return []

    async def _extract_turn(self, turn: _Turn, job: str, session: str, text: str) -> None:
        persona = turn.persona_id
        user_entry = self._history.get(turn.entry_id)
        if turn.action == "answer" and turn.question_id is not None:
            q = self._picker.get_question(turn.question_id)
            item = self._asklist.get(q.ask_item_id)
            drawer = "personal" if item.drawer == "both" else item.drawer
            entries = [self._history.get(q.entry_id), user_entry]
            related = self._related(_search_drawers(item.drawer), [q.text, text], persona=persona)
        else:
            # 没有在等的题：你是在主动教它或者在讲自己，抽屉由模型按内容选，没说时按 resolve_task_drawer
            drawer = str(resolve_task_drawer(text, work_words=self._settings.get("drawers.work_words")).drawer)
            entries = [user_entry]
            related = self._related(_ALL, [text], persona=persona)
        await self._extractor.run(job, mode="conversation", items=items_from_entries(entries), related=related,
                                  drawer=drawer, choose_drawer=True, ask_guesses=True,
                                  job_label=f"copyme:{session}", persona=persona,
                                  names=self._persona_names(persona))

    async def _reply_taught(self, op: str, session: str | None, gen: int, text: str, created: list[str]) -> None:
        oids: list[int] = []
        cards = 0
        with transaction(self._conn):
            if self._current(session, gen) and _has_teach_hint(text) and created:
                owner = self._owner(session)
                by_id = {r.id: r for r in self._memory.get_many(created)}
                for rid in created:
                    rec = by_id.get(rid)
                    if rec is None or rec.status not in SEARCHABLE:
                        continue
                    oids.append(self._notifier.enqueue(owner, OutgoingKind.TEXT, {
                        "text_key": "memory.remembered",
                        "params": {"content": rec.content, "drawer": t(f"drawer.{rec.drawer}")},
                        "record_ids": [rid]}))
                    _cid, coid = self._cards.create_in_txn(
                        owner, UNDO_CARD, {"text_key": "memory.undo", "params": {}},
                        [CardOption("undo", label_key="memory.undo")], data={"record_id": rid})
                    oids.append(coid)
                    cards += 1
            self._mark_step(op, "replied")
        for oid in oids:
            await self._notifier.announce(oid)
        if cards:
            await self._push("home.changed", {})

    async def _learn_file(self, i: int, path: Path, job: str, session: str, gen: int, text: str, op: str, *,
                          persona: str = DEFAULT_PERSONA) -> None:
        name = path.name
        parsed = await self._parse_one(path)
        if isinstance(parsed, ParseFailed):
            log_event(log, "copyme.file_failed", op_id=op, file_no=i)
            await self._say_file(op, i, session, gen, {"text_key": "task.failed", "params": {"reason": name}})
            return
        snap = parsed.snapshot
        fp = snap.fingerprint if snap is not None else fingerprint_of(path)
        size = snap.size if snap is not None else path.stat().st_size
        if not self._current(session, gen):
            return
        if persona == DEFAULT_PERSONA and self._exam.guard_import(fp, (parsed.email or {}).get("message_id")):
            log_event(log, "copyme.exam_contact", op_id=op, file_no=i)
            await self._say_file(op, i, session, gen, {
                "text_key": "copyme.file_held_out", "params": {"name": name}})
            return
        p_names = self._persona_names(persona)
        names = list(self._settings.get("profile.names") or []) if p_names is None else p_names
        authored = assign_authors(parsed, names, False)
        drawer = str(resolve_task_drawer(text, work_words=self._settings.get("drawers.work_words")).drawer)
        res = self._materials.add(rel_path=f"@copyme/{name}", source_no=None, drawer=drawer,
                                  author_class=authored.author_class, kind=parsed.kind, fingerprint=fp, size=size,
                                  meta={**parsed.meta, **({"email": parsed.email} if parsed.email is not None else {})},
                                  segments=authored.segments, persona=persona)
        if res.paused:
            await self._say_file(op, i, session, gen,
                                 {"text_key": "material.relearn_paused", "params": {"name": name}})
            return
        material = self._materials.get(res.material_id)
        chunks = self._materials.chunks(res.material_id)
        related = self._related((drawer,), [c.text[:200] for c in chunks[:3]], persona=persona)
        await self._extractor.run(job, mode="material", items=items_from_chunks(material, chunks), related=related,
                                  drawer=drawer, ask_guesses=True, job_label=f"copyme:{session}",
                                  persona=persona, names=p_names)
        result = self._job_result(job)
        await self._say_file(op, i, session, gen, {
            "text_key": "copyme.file_learned",
            "params": {"name": name, "count": len(result.get("created", [])),
                       "questions": len(result.get("asked", []))},
            "record_ids": list(result.get("created", []))})

    async def _say_file(self, op: str, i: int, session: str, gen: int, body: dict) -> None:
        oid = None
        with transaction(self._conn):
            if self._current(session, gen):
                oid = self._notifier.enqueue(self._owner(session), OutgoingKind.TEXT, body)
            self._mark_step(op, f"file:{i}")
        if oid is not None:
            await self._notifier.announce(oid)

    # ---- 结束 ----

    async def end(self, reason: str) -> None:
        """不拿锁：先置不在进行、generation 加一，再取消还在等的出题和提取，然后写小结（只读库）。"""
        with transaction(self._conn):
            st = self._state()
            if not st.active:
                return
            self._release_pending()
            self._conn.execute("UPDATE copyme_state SET active=0, question_id=NULL, generation=generation+1 "
                               "WHERE id=1")
        session = st.session_id
        persona = st.persona_id
        owner = self._owner(session)
        self._bg.cancel_job(f"copyme:{session}")
        log_event(log, "copyme.ended", session=session, reason=reason, persona=persona)
        diff = None
        if self._session_records(session):
            try:
                diff = await self._sketch.regenerate(persona=persona)
            except Exception as e:      # 速写没生成出来不影响小结；CancelledError 照常往外抛
                log_event(log, "copyme.sketch_failed", error_type=type(e).__name__)
        records = self._session_records(session)
        oids: list[int] = []
        with transaction(self._conn):
            if records:
                order = {b: n for n, b in enumerate(BLOCKS)}
                ordered = sorted(records, key=lambda r: order.get(r.block, len(order)))   # 稳定排序：块内按先后
                lines = [t("copyme.summary_header")]
                ids: list[str] = []
                for n, rec in enumerate(ordered, 1):
                    lines.append(t("memory.item_line", n=n, block=t(f"map.{rec.block}"), content=rec.content,
                                   drawer=t(f"drawer.{rec.drawer}")))
                    ids.append(rec.id)
                if diff is not None and (diff.added or diff.removed):
                    lines.append(t("sketch.changed"))
                    lines += [t("sketch.added", text=x) for x in diff.added]
                    lines += [t("sketch.removed", text=x) for x in diff.removed]
                lines.append(t("copyme.summary_fix_hint"))
                oid = self._notifier.enqueue(owner, OutgoingKind.TEXT, {"text": "\n".join(lines), "record_ids": ids})
                self._summaries.save("copyme", session, ids, oid)
                oids.append(oid)
            else:
                oids.append(self._notifier.enqueue(owner, OutgoingKind.TEXT,
                                                   {"text_key": "copyme.nothing_learned", "params": {}}))
            oids.append(self._notifier.enqueue(owner, OutgoingKind.TEXT, {"text_key": "copyme.ended", "params": {}}))
        for oid in oids:
            await self._notifier.announce(oid)
        await self._push("home.changed", {})

    async def idle_check(self) -> bool:
        st = self._state()
        if st.active and self._clock() - st.last_activity > IDLE_S:
            await self.end("idle")
            return True
        return False

    async def run_idle_forever(self, poll_s: float = 30.0) -> None:
        while True:
            await asyncio.sleep(poll_s)
            try:
                await self.idle_check()
            except Exception as e:     # CancelledError 不是 Exception，照常往外抛
                log_event(log, "copyme.idle_error", error_type=type(e).__name__)
