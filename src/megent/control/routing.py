"""Transactional delivery of routed inputs, including choices and corrections."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import uuid
from pathlib import Path

from megent.aio import spawn
from megent.cards import FREE_TEXT
from megent.chat_items import inbox_item
from megent.control.conversations import routed_item, with_conversation
from megent.control.intake import InboundMessage, HandleResult, _unlink_all, log, owned_path, place_inside, safe_file_name
from megent.db import now_iso, transaction
from megent.harness.inbox import (_copy_followup_files, _copy_into, _delivery_text, FOLLOWUP_NOTE,
                                  FOLLOWUP_SKIPPED, NONE)
from megent.harness.route import RouteDecision
from megent.harness.turns import current_controls, current_mode, followup_groups
from megent.history.store import EntryKind
from megent.logs import log_event
from megent.settings import Settings
from megent.tasks.store import Origin, TaskState as S, new_task_id

from megent.prompts import builtin
from megent.prompts.builtin import NOTE_MOVED as MOVED_NOTE


class RoutingDelivery:
    def __init__(self, intake, router, inbox):
        self.intake, self.router, self.inbox = intake, router, inbox
        self.conn, self.tasks, self.cards = router.conn, router.tasks, router.cards
        self._learn_now = False            # a file comparison was queued by _followup; kick it after the commit
        router.delivery = self
        self.inbox.on_followup_attachments = self._track_followup_attachments
        self.cards.on_answer("route_which", self._choose, self._after_choice)

    def _state(self, rid):
        return json.loads(self.conn.execute("SELECT data FROM route_inputs WHERE route_id=?", (rid,)).fetchone()[0])

    def _save(self, rid, data):
        self.conn.execute("INSERT OR REPLACE INTO route_inputs VALUES(?,?)", (rid, json.dumps(data, ensure_ascii=False)))

    def _path(self, path):
        return owned_path(self.intake.paths.home, path)

    def _work(self, tid):
        if Path(tid).name != tid or tid in (".", ".."):
            raise ValueError("invalid task directory")
        work = self._path(self.intake.paths.tasks_root / tid / "work")
        work.mkdir(parents=True, exist_ok=True)
        return work

    def validate_uploads(self, msg):
        expected = self.intake.paths.home / ("incoming-client" if msg.channel == "client" else "incoming")
        for path in msg.files:
            if path.parent != expected / safe_file_name(msg.external_id):
                raise ValueError("attachment outside message staging directory")
            self._path(path)

    def _copy(self, paths, directory, originals):
        names = []
        try:
            for src, original in zip(paths, originals, strict=True):
                dest = place_inside(self._path(directory), safe_file_name(original))
                names.append(_copy_into(str(self._path(src)), directory, dest.name))
        except BaseException:
            _unlink_all([directory / name for name in names])
            raise
        return names

    @staticmethod
    def _fingerprint(path):
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise ValueError("expected a regular file")
            return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, hashlib.file_digest(f, "sha256").hexdigest()]

    def _receipt(self, msg, decision, kept=None):
        rid = self.conn.execute(
            "INSERT INTO route_log(channel,external_id,route,candidates,at) VALUES(?,?,?,?,?)",
            (msg.channel, msg.external_id, decision.route, json.dumps(decision.candidates), now_iso())).lastrowid
        self._save(rid, dict(text=self.router.history.redactor.redact(msg.text).text, sent_at=msg.sent_at,
                             feishu_ms=msg.feishu_ms, originals=msg.orig_files or
                             [p.name for p in msg.files], placed=[], archive=[], kept=kept))
        return rid

    def _keep_returned(self, msg, decision):
        """Task 26: a read-only copy of each file you sent, kept before the routed transaction opens, when the message
        goes to a finished task (a follow-up). Copies and fsyncs only; no database writes. None when no follow-up."""
        learner = self.inbox.file_learner
        if learner is None or decision.kind != "task" or not decision.task_id or not msg.files:
            return None
        if self.tasks.get(decision.task_id).state not in (S.DONE, S.FAILED):
            return None
        originals = msg.orig_files or [p.name for p in msg.files]
        kept = []
        for src, name in zip(msg.files, originals, strict=True):
            try:
                kept.append(learner.stash(self._path(src), name))
            except OSError as e:              # no copy kept: this file is not learned from; it still comes along
                log_event(log, "route.learn_copy_failed", error_type=type(e).__name__)
                kept.append(None)
        return kept

    def _record(self, rid, decision, tid, inbox_id=None):
        self.conn.execute("UPDATE route_log SET route=?,task_id=?,inbox_id=? WHERE id=?",
                          (decision.route, tid, inbox_id, rid))

    def _new(self, msg, tid, names):
        from megent.personas import DEFAULT_PERSONA
        return self.intake._create_task_in_txn(tid, msg.text, msg.channel, msg.sent_at, names, msg.feishu_ms,
                                               (msg.channel, msg.external_id),
                                               persona_id=msg.persona_id or DEFAULT_PERSONA)

    def _followup(self, msg, old, names, originals, kept=None):
        tid = new_task_id()
        cfg = self.tasks.config(old.id)
        row = self.conn.execute("SELECT verified,unverified,not_done,nothing_to_do,files FROM deliveries "
                                "WHERE task_id=?", (old.id,)).fetchone()
        learner = self.inbox.file_learner
        learned: list[tuple[str, str, str]] | None = [] if learner is not None else None
        # kept: copies made before the transaction. Without them (a card answer, a move) the copy is kept here, inside
        # the transaction, as before.
        attachments, words, skipped = _copy_followup_files(
            self._work(old.id), self._work(tid),
            json.loads(row[4]) if row else [], [{"files": names, "orig_files": originals, "kept": kept}],
            learner.stash if learner is not None and kept is None else None, learned)
        sid = self.router.history.new_session(tid)
        basis = "default" if old.drawer_basis == "default_noted" else old.drawer_basis
        settings = Settings(self.conn)
        mode = current_mode(settings)
        self.tasks.create(sid, old.title, msg.channel, inbound_sent_at=msg.sent_at, task_id=tid, drawer=old.drawer,
                          drawer_basis=basis, project=old.project, open_groups=followup_groups(settings, cfg, mode),
                          prompt_version=cfg.prompt_version, origin=Origin.FOLLOWUP, follows_task=old.id,
                          caps=settings.get("limits.task_default"),
                          persona_id=old.persona_id, mode=mode, **current_controls(settings))
        eid = self.router.history.append(sid, EntryKind.USER_MESSAGE, {"text": msg.text, "files": words[0]},
                                         role="user", channel=msg.channel)
        note = builtin.NOTE_FOLLOWUP.format(
            title=old.title, delivery=_delivery_text(row, self.tasks.final_text(old.id), fast=old.mode == "fast"),
            files="、".join(attachments) or NONE)
        if skipped:
            note += builtin.NOTE_FOLLOWUP_SKIPPED.format(names="、".join(skipped))
        self.router.history.append(sid, EntryKind.SYSTEM_NOTE, {"text": note}, role="system")
        if learned and learner is not None:       # 你发来的附件的比对待办：和建新任务在同一个事务里（Task 26）
            learner.enqueue(old.id, tid, learned)
            self._learn_now = True
        return tid, eid, words[0]

    def _kick_learner(self) -> None:
        """After a commit: run the queued file comparisons now instead of at the next retry (Task 26)."""
        learner = self.inbox.file_learner
        if self._learn_now and learner is not None:
            self._learn_now = False
            spawn(learner.run_pending(), what="file_learner")

    def _deliver(self, rid, msg, decision):
        data = self._state(rid)
        if decision.kind == "answer" and decision.task_id is None:
            if self.cards.is_open(decision.card_id) and not msg.files:
                answer = msg.text.strip()
                if answer:
                    _, oids = self.cards.answer_in_txn(decision.card_id, FREE_TEXT, msg.channel, answer)
                    self.conn.execute("INSERT INTO route_answers VALUES(?,?,?,?,?,?)",
                                      (rid, decision.card_id, data["text"], "[]", "[]", msg.sent_at))
                    return None, None, oids
            decision = RouteDecision("new", "new")
        originals = data["originals"]
        tid = decision.task_id or new_task_id()
        old = self.tasks.get(tid) if decision.task_id else None
        cancelled = old and old.state is S.CANCELLED
        if cancelled:
            tid = new_task_id()
        work = self._work(tid)
        names = self._copy(msg.files, work, originals)
        copies = [work / n for n in names]
        try:
            created = eid = inbox_id = None
            oids = []
            if decision.kind == "new" or cancelled:
                eid = self._new(msg, tid, names)
                created = tid
            elif decision.kind == "answer" and self.cards.is_open(decision.card_id):
                answer = "\n".join([msg.text, *names]).strip()
                _, oids = self.cards.answer_in_txn(decision.card_id, FREE_TEXT, msg.channel, answer)
                self.conn.execute("INSERT OR REPLACE INTO route_answers VALUES(?,?,?,?,?,?)",
                                  (rid, decision.card_id, data["text"], json.dumps(names), json.dumps(originals),
                                   msg.sent_at))
            else:
                inbox_id = self.inbox.add_in_txn(tid, msg.channel, msg.external_id, msg.text, names, msg.sent_at,
                                                 decision.route, orig_files=originals)
                if inbox_id is None:
                    tid, eid, follow_names = self._followup(msg, old, names, originals, data.get("kept"))
                    copies.extend(self._work(tid) / n for n in follow_names)
                    created = tid
                elif decision.route == "single":
                    oids.append(self.router.notifier.enqueue(tid, "text", {"text_key": "route.ack",
                                                  "params": {"title": self.tasks.get(tid).title}}))
            data["fresh"] = decision.kind == "new" and decision.route != "moved"
            data["first_entry"] = eid
            data["placed"] = [[str(path), self._fingerprint(path)] for path in copies]
            if copies and not data["fresh"] and not data["archive"] and decision.route != "moved":
                folder = self._path(self.intake._routed_root / ("source-" + uuid.uuid4().hex))
                data["archive"] = [str(folder / n) for n in self._copy(msg.files, folder, originals)]
            self._save(rid, data)
            self._record(rid, decision, tid, inbox_id)
            self.conn.execute("UPDATE inbound_seen SET task_id=? WHERE channel=? AND external_id=?",
                              (tid, msg.channel, msg.external_id))
            return created, eid, oids
        except BaseException:
            _unlink_all(copies)
            raise

    async def handle(self, msg, decision, *, routed_op_id=None):
        held_dir = None
        kept = self._keep_returned(msg, decision)      # before the transaction (Task 26)
        try:
            with transaction(self.conn):
                if routed_op_id is not None:
                    changed = self.conn.execute(
                        "UPDATE routed_ops SET status='done',done_at=? WHERE id=? AND status='pending' "
                        "AND EXISTS (SELECT 1 FROM entries WHERE id=routed_ops.entry_id AND deleted=0)",
                        (now_iso(), routed_op_id)).rowcount
                    if not changed:
                        return HandleResult(True, None, False)
                elif not self.intake._mark_seen(msg):
                    _unlink_all(msg.files)
                    return HandleResult(True, None, False)
                rid = self._receipt(msg, decision, kept)
                if decision.kind in ("ask_task", "ask_card"):
                    held_dir = self.intake._routed_root / ("hold-" + uuid.uuid4().hex)
                    data = self._state(rid)
                    paths = [str(held_dir / n) for n in self._copy(msg.files, held_dir, data["originals"])]
                    held = dict(channel=msg.channel, external_id=msg.external_id, route_id=rid,
                                text=data["text"], files=paths, orig_files=data["originals"],
                                sent_at=msg.sent_at, feishu_ms=msg.feishu_ms)
                    card_id, oid = self.router.ask_in_txn(decision, held)
                    self._save(rid, {**data, "picker": card_id, "held_files": paths})
                    tid, eid, oids = None, None, [oid]
                else:
                    tid, eid, oids = self._deliver(rid, msg, decision)
        except BaseException:
            if held_dir is not None:
                shutil.rmtree(held_dir, ignore_errors=True)
            raise
        _unlink_all(msg.files)
        self._kick_learner()
        for oid in oids:
            await self.router.notifier.announce(oid)
        if decision.kind == "answer":
            await self._announce_answer(msg.channel, msg.external_id)
        if decision.kind in ("ask_task", "ask_card"):
            await self.cards.push("home.changed", {})
        await self._publish_inbox(rid)
        await self._publish_routed(rid)
        if tid:
            await self.intake._after_task_created(tid, eid, msg.channel, len(msg.files))
        else:
            self.intake._wake()
        return HandleResult(False, tid, False)

    def _choose(self, card, option):
        held = card.data["held"]
        if "command" in held:
            return self.router.commands.choose_control(card, option)
        effect = {}
        if "move" in held:
            oids = self.move(held["move"], option, effect)
        else:
            rid = held["route_id"]
            data = self._state(rid)
            if data.get("picker") != card.id:
                return []
            msg = self._message(rid, data, data["held_files"])
            if option == "new":
                decision = RouteDecision("new", "asked")
            elif card.data["questions"]:
                decision = RouteDecision("answer", "asked", self.cards.get(option).task_id, option)
            else:
                decision = self.router.target(option, "asked")
            self._save(rid, {**data, "picker": None})
            tid, eid, oids = self._deliver(rid, msg, decision)
            effect = {"route_id": rid, "created": [tid, eid, msg.channel, len(msg.files)] if tid else None,
                      "release": held["files"]}
        self.conn.execute("UPDATE cards SET data=json_set(data,'$.effect',json(?)) WHERE id=?",
                          (json.dumps(effect), card.id))
        return oids

    def _track_followup_attachments(self, inbox_id, work, names):
        row = self.conn.execute("SELECT id FROM route_log WHERE inbox_id=?", (inbox_id,)).fetchone()
        if row is None:
            return
        rid = row[0]
        data = self._state(rid)
        for name in names:
            try:
                path = self._path(work / name)
                signature = self._fingerprint(path)
            except (OSError, ValueError):
                continue
            data["placed"].append([str(path), signature])
        self._save(rid, data)

    def _message(self, rid, data, files):
        channel, external = self.conn.execute("SELECT channel,external_id FROM route_log WHERE id=?", (rid,)).fetchone()
        paths = []
        for raw in files:
            path = self._path(Path(raw))
            if path.parent.parent != self.intake._routed_root or not path.parent.name.startswith(("hold-", "source-")):
                raise ValueError("invalid staged route attachment")
            paths.append(path)
        return InboundMessage(channel, external, data["text"], data["sent_at"], paths, feishu_ms=data["feishu_ms"])

    async def _announce_answer(self, channel, external):
        row = self.conn.execute(
            "SELECT a.card_id FROM route_answers a JOIN route_log r ON r.id=a.route_id "
            "WHERE r.channel=? AND r.external_id=? ORDER BY r.id DESC LIMIT 1", (channel, external)).fetchone()
        if row:
            await self.cards.announce_answer(row[0], FREE_TEXT)

    async def _after_choice(self, card, option):
        await self.publish(card.data.get("effect", {}))
        held = card.data["held"]
        if "command" in held:
            await self.router.commands.after_choice(card)
        elif "move" not in held:
            await self._announce_answer(held["channel"], held["external_id"])

    def notice(self, key, **params):
        return self.router.notifier.enqueue(None, "text", {"text_key": key, "params": params})

    def recover_cleanup(self):
        rows = self.conn.execute("SELECT route_id,json_extract(data,'$.cleanup') FROM route_inputs "
                                 "WHERE json_type(data,'$.cleanup')='object'").fetchall()
        for rid, raw in rows:
            self._cleanup({**json.loads(raw), "cleanup_route": rid})

    def _cleanup(self, effect):
        for raw, signature in effect.get("remove", []):
            try:
                path = self._path(Path(raw))
                if self._fingerprint(path) == signature:
                    path.unlink()
            except (OSError, ValueError):
                pass
        for raw in effect.get("release", []):
            directory = Path(raw).parent
            if directory.parent == self.intake._routed_root and directory.name.startswith(("source-", "hold-")):
                try:
                    self._path(directory)
                except ValueError:
                    continue
                shutil.rmtree(directory, ignore_errors=True)
        if rid := effect.get("cleanup_route"):
            self.conn.execute("UPDATE route_inputs SET data=json_remove(data,'$.cleanup') WHERE route_id=?", (rid,))

    async def _publish_inbox(self, rid):
        if self.intake._push is None:
            return
        row = self.conn.execute(
            "SELECT i.id,i.task_id,i.text,i.files,i.created_at FROM route_log r JOIN task_inbox i ON i.id=r.inbox_id "
            "WHERE r.id=? AND i.status='unread'", (rid,)).fetchone()
        if row:
            item = with_conversation(self.conn, inbox_item(
                dict(id=row[0], task_id=row[1], text=row[2], files=json.loads(row[3]), created_at=row[4])))
            try:
                await self.intake._push("chat.appended", {"item": item})
            except Exception as exc:
                log_event(log, "intake.push_failed", task_id=row[1], error_type=type(exc).__name__)

    async def _publish_routed(self, rid):
        if self.intake._push is None:
            return
        item = routed_item(self.conn, rid)
        if item is not None:
            try:
                await self.intake._push("chat.appended", {"item": item})
            except Exception as exc:
                log_event(log, "intake.push_failed", route_id=rid, error_type=type(exc).__name__)

    async def publish(self, effect):
        self._cleanup(effect)
        if rid := effect.get("route_id"):
            await self._publish_inbox(rid)
            await self._publish_routed(rid)
        if effect.get("void"):
            await self.cards.push("card.updated", {"card_id": effect["void"], "status": "void", "answered_via": None})
        if effect.get("created"):
            await self.intake._after_task_created(*effect["created"])
        else:
            self.intake._wake()

    def void_picker(self, data, effect):
        if cid := data.get("picker"):
            updated = self.conn.execute("UPDATE cards SET status='void' WHERE id=? AND status='open'", (cid,))
            if updated.rowcount:
                effect["void"] = cid
            data["picker"] = None

    def move(self, rid, target, effect):
        route, inbox_id = self.conn.execute("SELECT route,inbox_id FROM route_log WHERE id=?", (rid,)).fetchone()
        if route == "moved":
            return [self.notice("task.already_moved")]
        data = self._state(rid)
        self.void_picker(data, effect)
        self._save(rid, data)
        entry = data.get("first_entry")
        if inbox_id:
            entry = self.conn.execute("SELECT entry_id FROM task_inbox WHERE id=?", (inbox_id,)).fetchone()[0]
            self.conn.execute("UPDATE task_inbox SET status='moved' WHERE id=?", (inbox_id,))
        q = self.conn.execute("SELECT card_id FROM route_answers WHERE route_id=?", (rid,)).fetchone()
        if q:
            entry = self.cards.get(q[0]).data.get("entry_id")
            self.conn.execute("UPDATE cards SET data=json_set(data,'$.delivered',json('true')) WHERE id=?", (q[0],))
        if entry:
            sid = self.router.history.get(entry).session_id
            self.router.history.delete(entry)
            self.router.history.append(sid, EntryKind.SYSTEM_NOTE, {"text": builtin.NOTE_MOVED}, role="system")
        files = data["archive"] or data.get("held_files", [])
        msg = self._message(rid, data, files)
        decision = RouteDecision("new" if target == "new" else "task", "moved",
                                 None if target == "new" else target)
        tid, eid, oids = self._deliver(rid, msg, decision)
        effect.update(route_id=rid, remove=data["placed"], release=data["archive"] + data.get("held_files", []),
                      cleanup_route=rid,
                      created=[tid, eid, msg.channel, len(files)] if tid else None)
        self.conn.execute("UPDATE route_inputs SET data=json_set(data,'$.cleanup',json(?)) WHERE route_id=?",
                          (json.dumps({"remove": effect["remove"], "release": effect["release"]}), rid))
        if target == "new":
            oids.append(self.notice("task.moved_to_new"))
        return oids
