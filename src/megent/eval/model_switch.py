"""Keep active model slots stable until their replacements have been evaluated."""
from __future__ import annotations

import json
import logging

from megent.aio import spawn
from megent.db import now_iso, transaction
from megent.eval.bg_bench import BgBench, SamplesForgotten
from megent.logs import log_event
from megent.outbox import OutgoingKind

log = logging.getLogger("megent.eval.model_switch")

_KINDS = {"work": "work_model", "background": "background_model"}
_ESTIMATE_KINDS = {"work": "exam_estimate_work", "background": "exam_estimate_bg"}
_BLIND_COUNT = 3


def _label(choice: dict | None) -> str:
    return f"{choice['provider']}/{choice['model']}" if choice else ""


def apply_slot_decision(conn, settings, rollout_id: int, slot: str, candidate: str, apply: bool) -> str:
    """Apply or decline exactly the candidate persisted for this rollout, within the caller's transaction."""
    provider, model = candidate.split("/", 1)
    choice = {"provider": provider, "model": model}
    if apply:
        slots = settings.get("models.slots")
        slots[slot] = choice
        settings.set("models.slots", slots)
    pending = f"models.pending_{slot}"
    if settings.get(pending) == choice:
        settings.set(pending, None)
    state = "applied" if apply else "kept"
    conn.execute("UPDATE rollouts SET status=?, decided_at=? WHERE id=?", (state, now_iso(), rollout_id))
    return state


class _Superseded(Exception):
    """The user changed the selection while the evaluation was running."""


class ModelSwitch:
    def __init__(self, conn, settings, runner, rollouts, cards, notifier, lookup=None, bench=None,
                 on_work_changed=None):
        self.conn, self.settings, self.runner, self.rollouts = conn, settings, runner, rollouts
        self.cards, self.notifier, self.lookup, self._bench = cards, notifier, lookup, bench
        self._on_work_changed = on_work_changed
        self._lock = rollouts.lock
        for kind in _ESTIMATE_KINDS.values():
            self.cards.on_answer(kind, self._on_estimate, self._after_estimate)

    async def intercept(self, new_slots: dict) -> dict:
        with transaction(self.conn):
            result, preserved, voided, notices = self._stage_slots(new_slots)
        await self._publish_changes(voided, notices)
        # The direct interception API leaves writing slots to the caller.
        latest = self.settings.get("models.slots")
        for slot in preserved:
            result[slot] = latest[slot]
        return result

    async def save_slots(self, new_slots: dict) -> int:
        """Commit slot settings, the staged selections and the cancelled rollouts together."""
        with transaction(self.conn):
            result, _, voided, notices = self._stage_slots(new_slots)
            version = self.settings.set("models.slots", result)
        await self.cards.push("settings.changed", {})
        await self._publish_changes(voided, notices)
        return version

    def _stage_slots(self, new_slots: dict) -> tuple[dict, list[str], list[str], list[int]]:
        self.settings._validate("models.slots", new_slots)
        current = self.settings.get("models.slots")
        result = dict(new_slots)
        preserved = []
        voided = []
        notices = []
        for slot, kind in _KINDS.items():
            selected = new_slots[slot]
            active = current[slot] or (current["work"] if slot == "background" else None)
            prospective = selected if selected and active and selected != active else None
            key = f"models.pending_{slot}"
            if prospective:
                result[slot] = current[slot]
                preserved.append(slot)
            if self.settings.get(key) != prospective:
                self.settings.set(key, prospective)
            rows = self.conn.execute(
                "SELECT id, candidate, blind_cards, estimate_card_id, candidate_run FROM rollouts"
                " WHERE kind=? AND status IN ('estimating','running','waiting_you')", (kind,),
            ).fetchall()
            for rid, old, blind, estimate, run_id in rows:
                if prospective and old == _label(prospective):
                    continue
                self.conn.execute("UPDATE rollouts SET status='superseded', decided_at=? WHERE id=?",
                                  (now_iso(), rid))
                ids = json.loads(blind)
                if estimate:
                    ids.append(estimate)
                if run_id:
                    # Blind cards may already be committed while the live push is still in progress.
                    ids.extend(cid for cid, in self.conn.execute(
                        "SELECT card_id FROM exam_blind WHERE run_id=?", (run_id,)))
                voided.extend(self.cards.void_ids_in_txn(ids))
                notices.append(self._enqueue("eval.superseded", old=old,
                                             new=_label(selected or active)))
        return result, preserved, voided, notices

    async def _publish_changes(self, voided: list[str], notices: list[int]) -> None:
        if voided:
            await self.cards.announce_void(voided)
        for oid in notices:
            await self.notifier.announce(oid)

    async def start(self) -> list[str]:
        statuses = []
        async with self._lock:
            if self.settings.get("system.paused_all") or self.settings.get("system.quarantine"):
                return statuses
            for slot in _KINDS:
                choice = self.settings.get(f"models.pending_{slot}")
                if not choice or (slot == "background" and self._bench is None):
                    continue
                try:
                    state = await self._evaluate(slot, choice)
                except _Superseded:
                    continue
                if state:
                    statuses.append(state)
        return statuses

    async def _apply_without_exam(self, choice: dict) -> str:
        """题库是空的（还没导入资料，没有考题可考）：干活模型直接换成候选。"""
        with transaction(self.conn):
            slots = self.settings.get("models.slots")
            previous = slots["work"]
            slots["work"] = choice
            self.settings.set("models.slots", slots)
            self.settings.set("models.pending_work", None)
            if previous and self.lookup is not None:
                self.lookup.start(_label(previous), _label(choice))
            oid = self._enqueue("eval.switched", model=_label(choice))
        await self.cards.push("settings.changed", {})
        await self.notifier.announce(oid)
        if self._on_work_changed is not None:
            self._on_work_changed()
        return "applied"

    async def _evaluate(self, slot: str, choice: dict) -> str | None:
        if slot == "work" and not self.runner.items_count():
            return await self._apply_without_exam(choice)
        kind = _KINDS[slot]
        candidate = _label(choice)
        slots = self.settings.get("models.slots")
        active = slots[slot] or (slots["work"] if slot == "background" else None)
        if not active or not slots["work"]:
            return None
        with transaction(self.conn):
            row = self.conn.execute(
                "SELECT id, status, estimate_card_id, current FROM rollouts WHERE kind=? AND candidate=?"
                " AND status IN ('estimating','running','waiting_you','failed') ORDER BY id DESC LIMIT 1",
                (kind, candidate),
            ).fetchone()
            if row is None:
                rid = self.conn.execute(
                    "INSERT INTO rollouts (kind,current,candidate,status,created_at) VALUES (?,?,?,'estimating',?)",
                    (kind, _label(active), candidate, now_iso()),
                ).lastrowid
                status, card_id = "estimating", None
            else:
                rid, status, card_id, previous = row
                if status != "waiting_you" and previous != _label(active):
                    self.conn.execute("UPDATE rollouts SET current=?, current_runs='[]', candidate_run=NULL WHERE id=?",
                                      (_label(active), rid))
        if status == "waiting_you" or (status == "estimating" and card_id and self.cards.is_open(card_id)):
            return status
        self._check_active(rid, allow_estimate=True)
        self.conn.execute("UPDATE rollouts SET status='running' WHERE id=?", (rid,))
        if slot == "work":
            return await self._work(rid, choice)
        return await self._background(rid, active, choice)

    def _on_estimate(self, card, option: str) -> list[int]:
        rid, slot = card.data["rollout_id"], card.data["slot"]
        row = self.conn.execute("SELECT candidate FROM rollouts WHERE id=? AND status='estimating'"
                                " AND estimate_card_id=?", (rid, card.id)).fetchone()
        if row is not None:
            if option == "run":
                self.conn.execute("UPDATE rollouts SET status='running' WHERE id=?", (rid,))
            else:
                apply_slot_decision(self.conn, self.settings, rid, slot, row[0], False)
        return []

    async def _after_estimate(self, card, option: str) -> None:
        if option == "run":
            spawn(self.start(), what="model_switch")
        else:
            await self.cards.push("settings.changed", {})

    def _check_active(self, rid: int, *, allow_estimate: bool = False) -> None:
        status = self.conn.execute("SELECT status FROM rollouts WHERE id=?", (rid,)).fetchone()
        if not status or status[0] not in (("running", "estimating", "failed") if allow_estimate else ("running",)):
            raise _Superseded()

    async def _work(self, rid: int, choice: dict) -> str:
        current_label = self.runner.label()
        candidate_label = self.runner.label(work=choice)
        current_items = getattr(self.runner, "active_item_ids", self.runner.items_count)
        item_ids = current_items()

        def check() -> None:
            self._check_active(rid)
            if self.runner.label() != current_label or current_items() != item_ids:
                raise _Superseded()

        current = list(self.rollouts.finished(current_label))
        while len(current) < 2:
            current.append(await self.runner.run(current_label, purpose="work_model_current", before_call=check))
            check()
        with transaction(self.conn):
            self.conn.execute("UPDATE rollouts SET current_runs=? WHERE id=?", (json.dumps(current[-2:]), rid))
            taken = {i for i, in self.conn.execute(
                "SELECT candidate_run FROM rollouts WHERE kind='work_model' AND id<>? AND candidate_run IS NOT NULL",
                (rid,),
            )}
        # Comparison uses the newest run by label, so create a fresh one when that run's cards already belonged elsewhere.
        finished = self.rollouts.finished(candidate_label)
        if candidate_label != current_label and finished and finished[-1] not in taken:
            run = finished[-1]
        else:
            run = await self.runner.run(candidate_label, purpose=f"work_model_candidate:{rid}", work=choice,
                                        before_call=check)
        check()
        self.conn.execute("UPDATE rollouts SET candidate_run=? WHERE id=?", (run, rid))
        blind_ids = await self.runner.ask_blind(run, _BLIND_COUNT)
        try:
            check()
        except _Superseded:
            await self.cards.void_ids(blind_ids)
            raise
        all_metrics = getattr(self.runner, "comparison_metrics", self.runner.compare)
        items = "\n".join(f"{name}：{before:.2f} → {after:.2f}" for name, before, after in
                          all_metrics(current_label, candidate_label))
        worse = self.runner.compare(current_label, candidate_label)
        with transaction(self.conn):
            oid = self._enqueue("eval.switch_ready", model=_label(choice), items=items, n=len(blind_ids))
            self.conn.execute("UPDATE rollouts SET status='waiting_you', blind_cards=?, worse=?, outgoing_id=? WHERE id=?",
                              (json.dumps(blind_ids), json.dumps(worse), oid, rid))
        await self.notifier.announce(oid)
        return "waiting_you"

    async def _background(self, rid: int, active: dict, choice: dict) -> str:
        judge = self.settings.get("models.slots")["work"]

        def check() -> None:
            self._check_active(rid)
            slots = self.settings.get("models.slots")
            if slots["work"] != judge or (slots["background"] or slots["work"]) != active:
                raise _Superseded()

        kwargs = {"before_call": check} if isinstance(self._bench, BgBench) else {}
        try:
            result = await self._bench.run(active, choice, **kwargs)
        except SamplesForgotten:
            log_event(log, "model_switch.samples_forgotten", rollout_id=rid)
            return "running"
        check()
        with transaction(self.conn):
            if result.verdict == "ok":
                state = apply_slot_decision(self.conn, self.settings, rid, "background", _label(choice), True)
                oid = None
            else:
                state = "waiting_you"
                if result.verdict == "worse":
                    oid = self._enqueue("eval.bg_worse", items="\n".join(result.items))
                else:
                    oid = self._enqueue("eval.bg_too_few", n=result.n, model=_label(choice))
                self.conn.execute("UPDATE rollouts SET status=?, outgoing_id=? WHERE id=?", (state, oid, rid))
        if oid is not None:
            await self.notifier.announce(oid)
        else:
            await self.cards.push("settings.changed", {})
        return state

    def waiting_id(self) -> int | None:
        row = self.conn.execute("SELECT id FROM rollouts WHERE kind='work_model' AND status='waiting_you'"
                                " ORDER BY id DESC LIMIT 1").fetchone()
        return row[0] if row else None

    def waiting(self) -> bool:
        return self.waiting_id() is not None

    async def decide(self, switch: bool, *, rollout_id: int | None = None) -> bool:
        rid = rollout_id if rollout_id is not None else self.waiting_id()
        with transaction(self.conn):
            row = self.conn.execute("SELECT current,candidate FROM rollouts WHERE id=? AND kind='work_model'"
                                    " AND status='waiting_you'", (rid,)).fetchone()
            if row is None:
                return False
            current, candidate = row
            apply_slot_decision(self.conn, self.settings, rid, "work", candidate, switch)
            if switch and self.lookup is not None:
                self.lookup.start(current, candidate)
            oid = self._enqueue("eval.switched" if switch else "eval.kept", model=candidate if switch else current)
        await self.cards.push("settings.changed", {})
        await self.notifier.announce(oid)
        if switch and self._on_work_changed is not None:
            self._on_work_changed()
        if switch and self.settings.get("models.pending_background") is not None:
            spawn(self.start(), what="model_switch")
        return True

    def background_line(self, task_id: str) -> dict | None:
        with transaction(self.conn):
            row = self.conn.execute("SELECT id, candidate FROM rollouts WHERE kind='background_model'"
                                    " AND status='applied' AND told_in_delivery=0 ORDER BY id DESC LIMIT 1").fetchone()
            if row is None:
                return None
            self.conn.execute("UPDATE rollouts SET told_in_delivery=1 WHERE kind='background_model'"
                              " AND status='applied' AND id<=?", (row[0],))
        return {"text_key": "deliver.background_switched", "params": {"model": row[1]}}

    def _enqueue(self, key: str, **params) -> int:
        return self.notifier.enqueue(None, OutgoingKind.TEXT, {"text_key": key, "params": params}, purpose="notice")
