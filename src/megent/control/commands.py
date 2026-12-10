"""Stage-two whole-message commands, dispatched ahead of ordinary conversation."""
from itertools import groupby

from megent.cards import CardOption
from megent.control.router import Routed
from megent.db import now_iso, transaction
from megent.eval.bg_bench import drop_samples, forget_epoch
from megent.habits.observe import invalidate_pending_observations
from megent.harness.route import RouteDecision
from megent.i18n import command_matches, t
from megent.memory.store import RecordStatus
from megent.notes.store import NoteRefused
from megent.outbox import OutgoingKind
from megent.schedules.parse import parse_schedule, parse_schedule_edit
from megent.schedules.rules import describe
from megent.schedules.store import ScheduleEditStale, ScheduleProposalExpired
from megent.settings import Settings
from megent.tasks.store import TERMINAL, TaskState

REFERENCED_KINDS = ("memory", "habit", "note")             # "参考了哪些"的顺序：记忆、习惯、笔记


class HarnessCommands:
    controls = ("pause", "continue", "stop_one")
    file_changes = ("undo_changes", "redo_changes")       # 撤回、恢复撤回（Task 17，用属性 snapshots）
    writeback_commands = ("undo_writeback",)
    lists_shown = ("referenced",)                          # "参考了哪些"（Task 19，用属性 lists）
    note_commands = ("notes", "note_wrong", "note_delete")
    habit_commands = ("skip_habit", "pause_habit", "habits", "habit_learning_pause", "habit_learning_resume", "habits_clear")
    schedule_commands = ("schedules", "schedule_pause", "schedule_resume", "schedule_delete", "schedule_edit", "catch_up")
    eval_commands = ("upgrade", "keep", "switch", "no_switch")
    computer_commands = ("computer_takeover", "computer_handback")
    skill_commands = ("skill_export", "skill_import", "skill_hint_decline")
    kinds = frozenset(("new_task", "other_task", "what_doing", "ledger_week", "letgo_revoke", "connector_remove",
                       "tidy_detail", "tidy_undo",
                       *file_changes, *writeback_commands, *controls, *lists_shown, *note_commands,
                       *habit_commands, *schedule_commands, "schedule_maybe", *eval_commands,
                       *computer_commands, *skill_commands))

    def __init__(self, conn, *, tasks, history, notifier, cards, inbox, task_router, forgetter=None, paths=None):
        self.conn, self.tasks, self.history, self.notifier = conn, tasks, history, notifier
        self.cards, self.inbox, self.task_router = cards, inbox, task_router
        self.pause = self.stop = self.snapshots = self.lists = self.recall = self.memory = None
        self.notes = self.schedules = self.schedule_runner = self.bg = self.rollouts = None
        self.model_switch = self.status = None
        self.ledger_view = None
        self.letgo = None
        self.connectors = None
        self.installer = None
        self.weekly_summary = None
        self.weekly = None
        self.weekly_forget = None
        self.takeover = None
        self.skill_exporter = self.skill_importer = self.skill_hints = self.skill_guard = None
        self.route_plain = None
        self.forgetter = forgetter
        self.paths = paths
        self.settings = Settings(conn)
        self._voided = {}
        if cards is not None:
            cards.on_answer("habits_clear", self._clear_habits, self._after_clear_habits)
        task_router.commands = self

    @property
    def habits(self):
        return self.recall.habits if self.recall is not None else None

    def classify(self, text):
        return self.classify_explicit(text) or self.classify_cue(text)

    def classify_explicit(self, text):
        if self.habits is not None and self.lists is not None:
            for key in self.habit_commands:
                if key == "habits_clear" and self.forgetter is None:
                    continue
                if match := command_matches(key, text):
                    return Routed(key, match.groupdict())
        if self.schedules is not None and self.lists is not None:
            for key in self.schedule_commands:
                if key == "catch_up" and self.schedule_runner is None:
                    continue
                if match := command_matches(key, text):
                    return Routed(key, match.groupdict())
        for commands, manager in ((self.eval_commands[:2], self.rollouts), (self.eval_commands[2:], self.model_switch)):
            for key in commands:
                if manager is not None and command_matches(key, text) and (rollout_id := manager.waiting_id()) is not None:
                    return Routed(key, {"rollout_id": rollout_id})
        if self.takeover is not None:
            for key in self.computer_commands:
                if command_matches(key, text):
                    return Routed(key, {})
        for key in ("new_task", "other_task", *self.file_changes, *self.writeback_commands, *self.controls):
            if match := command_matches(key, text):
                groups = match.groupdict()
                name = (groups.get("name") or "").strip()
                if key in self.controls and name:
                    if command_matches("continue_last", text):
                        continue
                    explicit = match.string[match.end("name"):].lstrip().startswith("那个")
                    if not explicit and not self.tasks.find_by_name(name, with_open_actions=(key == "stop_one")):
                        continue
                return Routed(key, groups)
        if self.status is not None and command_matches("what_doing", text):
            return Routed("what_doing", {})
        if self.ledger_view is not None and command_matches("ledger_week", text):
            return Routed("ledger_week", {})
        if self.letgo is not None and command_matches("letgo_revoke", text):
            return Routed("letgo_revoke", {})
        if match := command_matches("connector_remove", text):
            return Routed("connector_remove", match.groupdict())
        for key, manager in zip(self.skill_commands, (self.skill_exporter, self.skill_importer, self.skill_hints)):
            if manager is not None and (match := command_matches(key, text)):
                return Routed(key, match.groupdict())
        if command_matches("tidy_detail", text):
            return Routed("tidy_detail", {})
        if match := command_matches("tidy_undo", text):
            return Routed("tidy_undo", match.groupdict())
        if self.lists is not None and command_matches("referenced", text):
            return Routed("referenced", {})
        if self.notes is not None and self.lists is not None:
            for key in self.note_commands:
                if match := command_matches(key, text):
                    return Routed(key, match.groupdict())
        return None

    def classify_cue(self, text):
        if self.schedules is not None and self.bg is not None and command_matches("schedule_cue", text):
            return Routed("schedule_maybe", {})
        return None

    def _has_open_actions(self, tid: str) -> bool:
        return (
            self.conn.execute(
                "SELECT 1 FROM approvals ap JOIN actions a ON a.id = ap.action_id"
                " WHERE a.task_id=? AND ap.status IN ('pending', 'approved') LIMIT 1",
                (tid,),
            ).fetchone()
            is not None
        )

    def _apply_control(self, held, tid):
        kind, via = held["command"], held["channel"]
        if tid:
            state = self.tasks.get(tid).state
            if state in TERMINAL and not (kind == "stop_one" and state is TaskState.DONE and self._has_open_actions(tid)):
                return [self.task_router.delivery.notice("task.not_found", name=held["name"])], None
        if kind == "stop_one":
            return [], self.stop.record_task_in_txn(tid, via)
        result = self.pause.apply_in_txn(kind, tid, cap=held["cap"])
        return [result.oid] if result.oid is not None else [], result

    def choose_control(self, card, tid):
        held = card.data["held"]
        oids, effect = self._apply_control(held, tid)
        if held["command"] == "stop_one" and effect is not None:
            self.conn.execute("UPDATE cards SET data=json_set(data,'$.stop_request',?) WHERE id=?", (effect, card.id))
        return oids

    async def after_choice(self, card):
        if rid := card.data.get("stop_request"):
            await self.stop.clean_task_request(rid, card.data["held"]["channel"])
        elif card.data["held"]["command"] == "continue":
            self.pause.wake()

    async def _control(self, routed, channel, op_id):
        name = (routed.groups.get("name") or "").strip()
        cap = routed.groups.get("cap")
        held = dict(command=routed.kind, name=name, cap=float(cap) if cap else None, channel=channel)
        effect = None
        with transaction(self.conn):
            if op_id.startswith("op:") and self.conn.execute(
                    "SELECT status FROM routed_ops WHERE id=?", (op_id[3:],)).fetchone()[0] != "pending":
                return
            matches = self.tasks.find_by_name(name) if name else []
            if name and not matches and routed.kind == "stop_one":
                matches = self.tasks.find_by_name(name, with_open_actions=True)
            if name and not matches:
                oids = [self.task_router.delivery.notice("task.not_found", name=name)]
            elif len(matches) > 1:
                decision = RouteDecision("ask_task", "asked", candidates=tuple(t.id for t in matches))
                _, oid = self.task_router.ask_in_txn(decision, held)
                oids = [oid]
            else:
                oids, effect = self._apply_control(held, matches[0].id if matches else None)
            if op_id.startswith("op:"):
                self.conn.execute("UPDATE routed_ops SET status='done',done_at=? WHERE id=?", (now_iso(), op_id[3:]))
        for oid in oids:
            await self.notifier.announce(oid)
        if effect is not None:
            if routed.kind == "stop_one":
                await self.stop.clean_task_request(effect, channel)
            else:
                await self.pause.after_commit(effect)

    # ---- 撤回、恢复撤回（Task 17）----

    def _op_pending(self, op_id):
        return not op_id.startswith("op:") or self.conn.execute(
            "SELECT status FROM routed_ops WHERE id=?", (op_id[3:],)).fetchone()[0] == "pending"

    def _op_done(self, op_id):
        if op_id.startswith("op:"):
            self.conn.execute("UPDATE routed_ops SET status='done',done_at=? WHERE id=?", (now_iso(), op_id[3:]))

    def _undo_target(self, name, channel, reply_to, page_task):
        """name 给了按名字找（结束了的任务也算；有快照的、最近动过的优先）；没给用这句话引用的任务；
        再没有就用最近一个有快照的、不在跑的任务。"""
        if name:
            frag = name.lower()
            rows = self.conn.execute(
                "SELECT t.id, t.title, (SELECT MAX(s.id) FROM file_snapshots s WHERE s.task_id=t.id) AS snap "
                "FROM tasks t ORDER BY snap IS NULL, snap DESC, t.created_at DESC, t.rowid DESC").fetchall()
            return next((r[0] for r in rows if frag in r[1].lower()), None)
        tid, _ = self.task_router.task_of_reply(channel, reply_to)
        if tid is None and page_task and self.conn.execute("SELECT 1 FROM tasks WHERE id=?", (page_task,)).fetchone():
            tid = page_task
        if tid is not None:
            return tid
        r = self.conn.execute(
            "SELECT s.task_id FROM file_snapshots s JOIN tasks t ON t.id=s.task_id WHERE t.state<>? "
            "GROUP BY s.task_id ORDER BY MAX(s.id) DESC LIMIT 1", (TaskState.RUNNING.value,)).fetchone()
        return r[0] if r is not None else None

    def _blocked(self, task_id):
        """撤回、恢复撤回之前的两项检查：在跑 → undo.running；运行还没收尾或正在撤回中 → undo.finishing。"""
        if self.tasks.get(task_id).state is TaskState.RUNNING:
            return "undo.running"
        if self.tasks.has_open_run(task_id) or task_id in self.snapshots.restoring:
            return "undo.finishing"
        return None

    async def _file_changes(self, routed, channel, reply_to, page_task, op_id):
        notice = self.task_router.delivery.notice
        name = (routed.groups.get("name") or "").strip()
        undo = routed.kind == "undo_changes"
        task_id = None
        with transaction(self.conn):
            if not self._op_pending(op_id):
                return
            tid = self._undo_target(name, channel, reply_to, page_task) if undo else self.snapshots.last_undone()
            if tid is None:
                oids = [notice("task.not_found", name=name)]
            elif key := self._blocked(tid):
                oids = [notice(key, title=self.tasks.get(tid).title)]
            else:
                oids, task_id = [], tid
                self.snapshots.restoring.add(tid)     # 检查和加进集合之间没有 await
            if task_id is None:
                self._op_done(op_id)
        if task_id is not None:
            # 恢复文件放在事务外：before_undo 那一份先单独提交，恢复到一半出错也撤销得回来
            try:
                ok = self.snapshots.undo(task_id) if undo else self.snapshots.redo(task_id)
            finally:
                self.snapshots.restoring.discard(task_id)
            key = ("undo.done" if undo else "undo.redone") if ok else "undo.nothing"
            with transaction(self.conn):
                oids = [notice(key, title=self.tasks.get(task_id).title)]
                self._op_done(op_id)
        for oid in oids:
            await self.notifier.announce(oid)

    # ---- 参考了哪些（Task 19）----

    def _referenced_target(self, channel, reply_to, page_task):
        """这句话引用的那个任务（回复的消息、或在任务页面里说的）；没有就最近一个已交付的。"""
        tid, _ = self.task_router.task_of_reply(channel, reply_to)
        if tid is None and page_task:
            tid = page_task
        if tid is not None and self.conn.execute("SELECT 1 FROM tasks WHERE id=?", (tid,)).fetchone():
            return tid
        r = self.conn.execute("SELECT id FROM tasks WHERE delivered_at IS NOT NULL "
                              "ORDER BY delivered_at DESC, rowid DESC LIMIT 1").fetchone()
        return r[0] if r is not None else None

    def _referenced_text(self, kind, object_id):
        """读取清单条目的现有内容。"""
        if kind == "note":
            try:
                note = self.notes.get(object_id) if self.notes is not None else None
            except KeyError:
                note = None
            return note.content if note is not None and note.status == "active" else t("memory.scrubbed")
        try:
            rec = self.memory.get(object_id) if self.memory is not None else None
        except KeyError:
            rec = None
        if rec is None or rec.status is RecordStatus.DELETED:
            return t("memory.scrubbed")
        return rec.content

    async def _referenced(self, channel, reply_to, page_task, op_id):
        with transaction(self.conn):
            if not self._op_pending(op_id):
                return
            tid = self._referenced_target(channel, reply_to, page_task)
            if tid is None:
                oid = self.task_router.delivery.notice("task.not_found", name="")
            else:
                rows = self.conn.execute(
                    "SELECT kind, object_id FROM context_ledger WHERE task_id=? AND kind IN ('memory','habit','note') "
                    "ORDER BY at, rowid", (tid,)).fetchall()
                ordered = [(k, obj) for k in REFERENCED_KINDS for kk, obj in rows if kk == k]
                counts = {k: sum(1 for kk, _ in ordered if kk == k) for k in REFERENCED_KINDS}
                parts = [{"text_key": "task.prefix", "params": {"title": self.tasks.get(tid).title}},
                         {"text_key": "deliver.referenced",
                          "params": {"m": counts["memory"], "h": counts["habit"], "k": counts["note"]}}]
                for n, (k, object_id) in enumerate(ordered, 1):
                    parts.append({"text": f"{n}. [{t(f'referenced.kind.{k}')}] {self._referenced_text(k, object_id)}"})
                self.lists.save("referenced", tid, [f"{k}:{object_id}" for k, object_id in ordered])
                # record_ids：忘掉其中一条时，Forgetter 按它把这条消息换成"已经忘掉了"（和阶段 1 的约定一样）
                body = {"parts": parts, "record_ids": [obj for k, obj in ordered if k in ("memory", "habit")],
                        "note_ids": [obj for k, obj in ordered if k == "note"]}
                oid = self.notifier.enqueue(tid, OutgoingKind.TEXT, body, purpose="notice")
            self._op_done(op_id)
        await self.notifier.announce(oid)

    def _list_notes(self):
        items: list[str] = []
        parts = []
        for drawer, notes in groupby(self.notes.list(None), key=lambda note: note.drawer):
            parts.append({"text_key": "notes.title", "params": {"drawer": t(f"drawer.{drawer}")}})
            for note in notes:
                items.append(f"note:{note.id}")
                suffix = t("notes.void_suffix") if note.status == "void" else ""
                parts.append({"text": f"{len(items)}. [{note.topic}] {note.content}{suffix}"})
        self.lists.save("notes", None, items)
        if not parts:
            return self.task_router.delivery.notice("notes.empty")
        body = {"parts": parts, "note_ids": [item.removeprefix("note:") for item in items]}
        return self.notifier.enqueue(None, OutgoingKind.TEXT, body, purpose="notice")

    def _change_note(self, kind, n):
        notice = self.task_router.delivery.notice
        item = self.lists.resolve("notes", int(n)) if len(n) <= 18 else None
        if item is not None and item.startswith("note:"):
            note_id = item.removeprefix("note:")
            try:
                if kind == "note_wrong":
                    self.notes.void(note_id)
                    return notice("notes.voided", n=n)
                if self.notes.get(note_id).status != "deleted":
                    self.notes.delete(note_id)
                    return notice("notes.deleted", n=n)
            except (KeyError, NoteRefused):
                pass
        return notice("memory.no_such_item", n=n)

    async def _notes(self, routed, op_id):
        with transaction(self.conn):
            if not self._op_pending(op_id):
                return
            oid = self._list_notes() if routed.kind == "notes" else self._change_note(routed.kind, routed.groups["n"])
            self._op_done(op_id)
        await self.notifier.announce(oid)
        await self._announce_skill_drops()

    async def _announce_skill_drops(self):
        if self.skill_guard is not None:
            for oid in self.skill_guard.announcements():
                await self.notifier.announce(oid)

    def _list_habits(self):
        rows = self.habits.rows()
        ids = [row["record_id"] for row in rows]
        self.lists.save("habits", None, [f"habit:{rid}" for rid in ids])
        if not rows:
            return self.task_router.delivery.notice("habit.list_empty")
        parts = [{"text_key": "habit.list_title"}]
        for n, row in enumerate(rows, 1):
            parts.append({"text_key": "habit.list_line", "params": {
                "n": n, "context": row["context"], "practice": row["content"], "evidence": row["evidence"],
                "last": row["last_used_at"][:10] if row["last_used_at"] else t("habit.last_unused")}})
            if row["paused"]:
                parts.append({"text_key": "habit.list_paused"})
        return self.notifier.enqueue(None, OutgoingKind.TEXT, {"parts": parts, "record_ids": ids}, purpose="notice")

    def _clear_habits(self, card, option):
        if option != "clear":
            return []
        epoch = forget_epoch(self.conn)
        for rid, in self.conn.execute("SELECT id FROM memory_records WHERE type='habit' AND status<>'deleted'").fetchall():
            self.forgetter.forget(rid, with_source=False, via=card.answered_via)
        invalidate_pending_observations(self.conn)
        drop_samples(self.conn)
        if forget_epoch(self.conn) == epoch:
            self.conn.execute("UPDATE forget_epoch SET n=n+1 WHERE id=1")
        self.conn.execute("DELETE FROM habit_skips")
        self.conn.execute("DELETE FROM habit_blocks")
        self.conn.execute("DELETE FROM habit_observations")
        self.conn.execute("DELETE FROM habits")
        self._voided[card.id] = self.cards.void_kinds_in_txn(("habit", "habit_edit", "habit_revise"))
        return [self.task_router.delivery.notice("habit.cleared")]

    async def _after_clear_habits(self, card, option):
        voided = self._voided.pop(card.id, [])
        if self.weekly_forget is not None:
            voided.extend(self.weekly_forget.voided_cards())
        await self.cards.announce_void(voided)
        if self.skill_guard is not None:
            for oid in self.skill_guard.announcements():
                await self.notifier.announce(oid)

    def _change_habit(self, routed, channel, reply_to, page_task, op_id):
        n = routed.groups["n"]
        number = int(n) if len(n) <= 18 else 0
        lists = ("referenced", "habits", "notes") if routed.kind == "pause_habit" else ("referenced", "habits")
        item = self.lists.resolve_newest(lists, number) if number else None
        key = "memory.no_such_item"
        if item:
            kind, rid = item.split(":", 1)
            if routed.kind == "skip_habit" and kind == "habit":
                tid = self._referenced_target(channel, reply_to, page_task)
                if tid and self.conn.execute("SELECT 1 FROM habits WHERE record_id=?", (rid,)).fetchone():
                    self.habits.skip(tid, rid)
                    key = "habit.skipped"
            elif routed.kind == "pause_habit":
                if kind == "habit" and self.habits.pause(rid):
                    key = "habit.paused"
                elif kind == "memory":
                    rec = self.memory.get(rid)
                    if rec.status in (RecordStatus.ACTIVE, RecordStatus.DISABLED):
                        if rec.status is RecordStatus.ACTIVE:
                            self.memory.set_status(f"habit-pause:{op_id}", rid, rec.version, RecordStatus.DISABLED,
                                                   "review_wrong")
                        key = "memory.disabled"
                elif kind == "note" and self.notes is not None:
                    self.notes.void(rid)
                    key = "notes.voided"
        return self.task_router.delivery.notice(key, n=n)

    async def _habits(self, routed, channel, reply_to, page_task, op_id):
        with transaction(self.conn):
            if not self._op_pending(op_id):
                return
            notice = self.task_router.delivery.notice
            kind = routed.kind
            if kind == "habits":
                oid = self._list_habits()
            elif kind in ("habit_learning_pause", "habit_learning_resume"):
                paused = kind == "habit_learning_pause"
                self.settings.set("habits.learning", {**self.settings.get("habits.learning"), "paused": paused})
                oid = notice("habit.learning_paused" if paused else "habit.learning_resumed")
            elif kind == "habits_clear":
                n, = self.conn.execute("SELECT count(*) FROM memory_records WHERE type='habit' AND status<>'deleted'").fetchone()
                m, = self.conn.execute("SELECT count(*) FROM habit_observations").fetchone()
                _, oid = self.cards.create_in_txn(None, kind,
                    {"text_key": "habit.clear_confirm", "params": {"n": n, "m": m}},
                    [CardOption("clear", label_key="habit.option.clear"), CardOption("keep", label_key="habit.option.keep")])
            else:
                try:
                    oid = self._change_habit(routed, channel, reply_to, page_task, op_id)
                except (KeyError, NoteRefused):
                    oid = notice("memory.no_such_item", n=routed.groups["n"])
            self._op_done(op_id)
        await self.notifier.announce(oid)
        await self._announce_skill_drops()

    async def _schedule_proposal(self, text, files, channel, entry_id, op_id):
        parsed = None if files else await parse_schedule(self.bg, text, self.schedules.now())
        if parsed is None:
            return await self.route_plain(text, files, channel, op_id)
        with transaction(self.conn):
            if not self._op_pending(op_id):
                return
            if not self._schedule_source_live(entry_id):
                self._op_done(op_id)
                return
            try:
                _, oid = self.schedules.propose_in_txn(text, entry_id, parsed)
            except ScheduleProposalExpired:
                oid = self.task_router.delivery.notice("schedule.expired", what=parsed["task_text"],
                                                       when=describe(parsed["rule"]))
            self._op_done(op_id)
        await self.notifier.announce(oid)
        await self.cards.push("home.changed", {})

    def _schedule_source_live(self, entry_id):
        return self.conn.execute("SELECT 1 FROM entries WHERE id=? AND deleted=0 AND role='user'",
                                 (entry_id,)).fetchone() is not None

    def _list_schedules(self):
        rows = self.schedules.list_active()
        self.lists.save("schedules", None, [f"schedule:{row['id']}" for row in rows])
        if not rows:
            return self.task_router.delivery.notice("schedule.list_empty")
        parts = [{"text_key": "schedule.list_title"}]
        for n, row in enumerate(rows, 1):
            parts.append({"text_key": "schedule.list_line", "params": {
                "n": n, "when": describe(row["rule"]), "what": row["task_text"],
                "drawer": t(f"drawer.{row['drawer']}"),
                "paused": t("schedule.edited_paused") if row["status"] == "paused" else ""}})
        body = {"parts": parts, "schedule_sources": [row["id"] for row in rows]}
        return self.notifier.enqueue(None, OutgoingKind.TEXT, body, purpose="notice")

    async def _scheduled_commands(self, routed, text, entry_id, op_id):
        kind = routed.kind
        n = routed.groups.get("n", "")
        number = int(n) if n and len(n) <= 18 else 0
        kinds = ("schedules", "missed") if kind == "catch_up" else ("schedules",)
        item = self.lists.resolve_newest(kinds, number) if number else None
        row = self.schedules.get(item.removeprefix("schedule:")) if item else None
        rest = None
        parsed = None
        if kind == "schedule_edit" and row and row["status"] in ("active", "paused"):
            match = command_matches("schedule_edit", text)
            if match is not None:
                rest = match.group("rest")
                parsed = await parse_schedule_edit(self.bg, row, rest, self.schedules.now())
        oid = catch_up = None
        voided = []
        with transaction(self.conn):
            if not self._op_pending(op_id):
                return
            if kind == "schedule_edit" and not self._schedule_source_live(entry_id):
                self._op_done(op_id)
                return
            notice = self.task_router.delivery.notice
            if kind == "schedules":
                oid = self._list_schedules()
            elif row is None:
                oid = notice("memory.no_such_item", n=n)
            elif kind == "catch_up":
                catch_up = self.schedule_runner.catch_up_in_txn(row["id"], n=number)
            elif row["status"] not in ("active", "paused"):
                oid = notice("memory.no_such_item", n=n)
            elif kind == "schedule_edit":
                if parsed is None:
                    oid = notice("schedule.edit_unclear", n=n)
                else:
                    edited = t("schedule.edited_source", original=row["text"], change=rest)
                    try:
                        _, oid = self.schedules.propose_in_txn(edited, entry_id, parsed, replaces=row["id"],
                                                               drawer=row["drawer"], base_rev=row["rev"])
                    except ScheduleProposalExpired:
                        oid = notice("schedule.expired", what=parsed["task_text"], when=describe(parsed["rule"]))
                    except ScheduleEditStale:
                        oid = notice("schedule.edit_stale", what=row["task_text"])
            elif kind == "schedule_pause":
                self.schedules.pause(row["id"])
                oid = notice("schedule.paused", n=n)
            elif kind == "schedule_resume":
                status = self.schedules.resume(row["id"])
                oid = (notice("schedule.resume_expired", n=n, when=describe(row["rule"]))
                       if status == "expired" else notice("schedule.resumed", n=n))
            else:
                voided = self.schedules.delete_in_txn(row["id"])
                oid = notice("schedule.deleted", n=n)
            self._op_done(op_id)
        if catch_up is not None:
            await self.schedule_runner.publish_catch_up(catch_up)
        if oid is not None:
            await self.notifier.announce(oid)
        await self.cards.announce_void(voided)

    async def _what_doing(self, op_id):
        with transaction(self.conn):
            if not self._op_pending(op_id):
                return
            oid = self.notifier.enqueue(None, OutgoingKind.TEXT, self.status.text(), purpose="notice")
            self._op_done(op_id)
        await self.notifier.announce(oid)

    async def _undo_writeback(self, routed, op_id):
        from megent.files.writeback import undo as undo_writeback
        from megent.paths import Paths
        notice = self.task_router.delivery.notice
        action_id = int(routed.groups["id"])
        paths = self.paths if self.paths is not None else Paths.from_env()
        oids: list[int] = []
        with transaction(self.conn):
            if not self._op_pending(op_id):
                return
            row = self.conn.execute(
                "SELECT kind, status FROM actions WHERE id=?",
                (action_id,),
            ).fetchone()
            if row is None or row[0] != "file_write" or row[1] != "ok":
                oids = [notice("file.undo_not_found", id=action_id)]
                self._op_done(op_id)
                res = None
            else:
                res = undo_writeback(self.conn, paths, action_id)
                if res["restored"]:
                    oids.append(notice("file.undo_done", id=action_id, n=len(res["restored"])))
                for sk in res["skipped"]:
                    oids.append(notice("file.undo_skipped", to=sk["to"]))
                self._op_done(op_id)
        for oid in oids:
            await self.notifier.announce(oid)

    async def _ledger_week(self, op_id):
        with transaction(self.conn):
            if not self._op_pending(op_id):
                return
            oid = self.notifier.enqueue(None, OutgoingKind.TEXT, {"parts": self.ledger_view.week_parts()}, purpose="notice")
            self._op_done(op_id)
        await self.notifier.announce(oid)

    async def _computer_takeover_cmd(self, kind: str, op_id):
        with transaction(self.conn):
            if not self._op_pending(op_id):
                return
            self._op_done(op_id)
        if kind == "computer_takeover":
            key = await self.takeover.takeover(None, "user")
        else:
            key = await self.takeover.handback(None)
        if key not in ("computer.taken_over", "computer.handed_back"):
            with transaction(self.conn):
                oid = self.notifier.enqueue(None, OutgoingKind.TEXT, {"text_key": key, "params": {}}, purpose="notice")
            await self.notifier.announce(oid)

    async def _letgo_revoke(self, channel, reply_to, page_task, op_id):
        notice = self.task_router.delivery.notice
        tid, _ = self.task_router.task_of_reply(channel, reply_to)
        if tid is None:
            tid = page_task
        if tid is None:
            key, scene = "letgo.none", ""
        else:
            scene = await self.letgo.scene_label_for_task(tid)
            key = await self.letgo.revoke_for_task(tid)
        with transaction(self.conn):
            if not self._op_pending(op_id):
                return
            oid = notice(key, scene=scene) if key == "letgo.revoked" else notice(key)
            self._op_done(op_id)
        await self.notifier.announce(oid)

    async def _connector_remove(self, routed, channel, reply_to, page_task, op_id):
        from megent.connectors.store import ConnectorStore
        notice = self.task_router.delivery.notice
        raw_name = (routed.groups.get("name") or "").strip().strip("。.!！?？")
        store = ConnectorStore(self.conn)
        drawer_filter: str | None = None
        lookup_name = raw_name
        for prefix, dval in (("个人的", "personal"), ("个人", "personal"), ("personal ", "personal"),
                             ("工作的", "work"), ("工作", "work"), ("work ", "work")):
            if lookup_name.lower().startswith(prefix):
                rest = lookup_name[len(prefix):].strip()
                if rest:
                    drawer_filter = dval
                    lookup_name = rest
                    break

        matches = store.by_title(lookup_name, drawer_filter)
        if len(matches) > 1 and drawer_filter is None:
            tid, _ = self.task_router.task_of_reply(channel, reply_to)
            tid = tid or page_task
            if tid is not None:
                try:
                    t_drawer = self.tasks.get(tid).drawer.value
                except Exception:
                    t_drawer = None
                if t_drawer in ("work", "personal"):
                    narrowed = [m for m in matches if m["drawer"] == t_drawer]
                    if len(narrowed) == 1:
                        matches = narrowed

        oid: int | None = None
        removed_title: str | None = None
        if not matches:
            with transaction(self.conn):
                if not self._op_pending(op_id):
                    return
                oid = notice("connector.not_found", name=raw_name)
                self._op_done(op_id)
        elif len(matches) > 1:
            drawers = "、".join(t(f"drawer.{m['drawer']}") for m in matches)
            with transaction(self.conn):
                if not self._op_pending(op_id):
                    return
                oid = notice("connector.which", name=lookup_name, drawers=drawers)
                self._op_done(op_id)
        else:
            target = matches[0]
            removed_title = target["title"]
            remover = self.connectors or self.installer
            if remover is not None:
                await remover.remove(target["id"])
            with transaction(self.conn):
                if not self._op_pending(op_id):
                    return
                oid = notice("connector.removed", title=removed_title)
                self._op_done(op_id)
        if oid is not None:
            await self.notifier.announce(oid)

    def _command_drawer(self, channel, reply_to, page_task) -> str | None:
        tid = page_task or (self.task_router.task_of_reply(channel, reply_to)[0] if reply_to else None)
        if tid:
            try:
                dval = self.tasks.get(tid).drawer.value
                if dval in ("work", "personal"):
                    return dval
            except KeyError:
                pass
        return None

    async def _tidy_detail(self, channel, reply_to, page_task, op_id):
        ws = self.weekly_summary or self.weekly
        if ws is None:
            return
        drawer = self._command_drawer(channel, reply_to, page_task)
        with transaction(self.conn):
            if not self._op_pending(op_id):
                return
            parts = ws.detail_parts(drawer)
            oid = self.notifier.enqueue(None, OutgoingKind.TEXT, {"parts": parts})
            self._op_done(op_id)
        await self.notifier.announce(oid)

    async def _tidy_undo(self, routed, channel, reply_to, page_task, op_id):
        ws = self.weekly_summary or self.weekly
        if ws is None:
            return
        n = int(routed.groups["n"])
        drawer = self._command_drawer(channel, reply_to, page_task)
        with transaction(self.conn):
            if not self._op_pending(op_id):
                return
            parts = ws.undo_parts(n, drawer)
            oid = self.notifier.enqueue(None, OutgoingKind.TEXT, {"parts": parts})
            self._op_done(op_id)
        await self.notifier.announce(oid)

    async def _skill_command(self, routed, channel, reply_to, page_task, op_id):
        from megent.skills.export import ExportRefused
        if not self._op_pending(op_id):
            return
        tid = self._referenced_target(channel, reply_to, page_task)
        notice = self.task_router.delivery.notice
        if routed.kind == "skill_export":
            try:
                with transaction(self.conn):
                    did, oid = self.skill_exporter.start_in_txn(tid)
                    self._op_done(op_id)
                self.skill_exporter.launch(did)
                if oid is not None:
                    await self.notifier.announce(oid)
            except ExportRefused as error:
                with transaction(self.conn):
                    oid = notice(error.key, **error.params)
                    self._op_done(op_id)
                await self.notifier.announce(oid)
            return
        with transaction(self.conn):
            if not self._op_pending(op_id):
                return
            if routed.kind == "skill_import":
                self.skill_importer.stage_chat_url_in_txn(routed.groups["url"], tid)
                oid = notice("skill.import_from_chat")
            else:
                oid = notice("skill.hint_declined") if tid and self.skill_hints.decline_in_txn(tid) else None
            self._op_done(op_id)
        if oid is not None:
            await self.notifier.announce(oid)

    async def handle(self, routed, text, files, channel, entry_id, reply_to, page_task, op_id):
        if routed.kind in self.skill_commands:
            return await self._skill_command(routed, channel, reply_to, page_task, op_id)
        if routed.kind == "what_doing":
            return await self._what_doing(op_id)
        if routed.kind in self.computer_commands:
            return await self._computer_takeover_cmd(routed.kind, op_id)
        if routed.kind == "ledger_week":
            return await self._ledger_week(op_id)
        if routed.kind == "letgo_revoke":
            return await self._letgo_revoke(channel, reply_to, page_task, op_id)
        if routed.kind == "connector_remove":
            return await self._connector_remove(routed, channel, reply_to, page_task, op_id)
        if routed.kind == "tidy_detail":
            return await self._tidy_detail(channel, reply_to, page_task, op_id)
        if routed.kind == "tidy_undo":
            return await self._tidy_undo(routed, channel, reply_to, page_task, op_id)
        if routed.kind in self.controls:
            return await self._control(routed, channel, op_id)
        if routed.kind in self.file_changes:
            return await self._file_changes(routed, channel, reply_to, page_task, op_id)
        if routed.kind in self.writeback_commands:
            return await self._undo_writeback(routed, op_id)
        if routed.kind in self.lists_shown:
            return await self._referenced(channel, reply_to, page_task, op_id)
        if routed.kind in self.note_commands:
            return await self._notes(routed, op_id)
        if routed.kind in self.habit_commands:
            return await self._habits(routed, channel, reply_to, page_task, op_id)
        if routed.kind == "schedule_maybe":
            return await self._schedule_proposal(text, files, channel, entry_id, op_id)
        if routed.kind in self.schedule_commands:
            return await self._scheduled_commands(routed, text, entry_id, op_id)
        if routed.kind in self.eval_commands:
            manager = self.rollouts if routed.kind in self.eval_commands[:2] else self.model_switch
            return await manager.decide(routed.kind in ("upgrade", "switch"), rollout_id=routed.groups["rollout_id"])
        delivery = self.task_router.delivery
        effect = {}
        with transaction(self.conn):
            row = self.conn.execute("SELECT id,task_id,route,inbox_id FROM route_log WHERE channel=? ORDER BY id DESC LIMIT 1",
                                    (channel,)).fetchone()
            standalone_answer = row is not None and row[1] is None and self.conn.execute(
                "SELECT 1 FROM route_answers WHERE route_id=?", (row[0],)).fetchone() is not None
            if not row or standalone_answer:
                oids = [delivery.notice("task.not_found", name="")]
            elif row[2] in ("new", "button") or delivery._state(row[0]).get("fresh"):
                oids = [delivery.notice("task.already_new", title=self.tasks.get(row[1]).title)]
            elif row[2] == "moved":
                oids = [delivery.notice("task.already_moved")]
            elif routed.kind == "new_task":
                oids = delivery.move(row[0], "new", effect)
            else:
                ids = tuple(r[0] for r in self.task_router.candidates(exclude=row[1]))
                data = delivery._state(row[0])
                delivery.void_picker(data, effect)
                cid, oid = self.task_router.ask_in_txn(RouteDecision("ask_task", "asked", candidates=ids),
                                                       {"move": row[0]})
                delivery._save(row[0], {**data, "picker": cid})
                oids = [oid]
            if op_id.startswith("op:"):
                self.conn.execute("UPDATE routed_ops SET status='done',done_at=? WHERE id=?", (now_iso(), op_id[3:]))
        for oid in oids:
            await self.notifier.announce(oid)
        await delivery.publish(effect)
