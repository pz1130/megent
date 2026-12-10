"""Shared execution lifecycle for outbound approval-gated actions (send, trash, connector calls)."""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
from datetime import datetime
from typing import Any
from weakref import WeakValueDictionary

from megent.aio import spawn
from megent.cards import Card, CardOption, CardService, new_card_id
from megent.db import now_iso, transaction
from megent.harness.actions import ActionLedger
from megent.harness.approvals import ApprovalStore
from megent.harness.limits import SEND_RETRY_EVERY_S
from megent.i18n import t
from megent.outbox import Notifier, OutgoingKind

log = logging.getLogger("megent.harness.executor")


def _parse_iso(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def reason_text(why: str | None) -> str:
    """Translate an internal void/failure reason code to the active UI language."""
    if not why:
        return t("reason.expired")
    try:
        return t(f"reason.{why}")
    except KeyError:
        return str(why)


class ApprovalExecutor:
    """Base executor handling approval re-checks, claims, 24h expiry re-ask, pause/stop, sweep, and recovery."""

    kind: str = ""
    retry_every_s: float = SEND_RETRY_EVERY_S

    def __init__(
        self,
        conn,
        settings,
        ledger: ActionLedger,
        approvals: ApprovalStore,
        cards: CardService,
        notifier: Notifier,
        letgo=None,
        clock=time.time,
    ) -> None:
        self.conn = conn
        self.settings = settings if settings is not None else approvals.settings
        self.ledger = ledger
        self.approvals = approvals
        self.cards = cards
        self.notifier = notifier
        self.letgo = letgo
        self.clock = clock
        self._locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
        self._reask_oids: dict[str, int] = {}
        self._paused_notified: set[int] = set()
        self._last_attempt: dict[int, float] = {}

    def _lock_for(self, action_id: int) -> asyncio.Lock:
        lock = self._locks.get(action_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[action_id] = lock
        return lock

    def _drop_payload(self, action_id: int) -> None:
        payloads = getattr(self, "_payloads", None)
        if payloads is not None:
            payloads.drop(action_id)

    def _extra_check(self, approval: dict[str, Any]) -> str | None:
        return None

    def _scope_epoch_in_txn(self, action_id: int) -> int | None:
        return None

    def _build_reask_prompt(self, old_card: Card, prefix: dict[str, Any]) -> dict[str, Any]:
        base = old_card.prompt
        if isinstance(base, dict) and isinstance(base.get("parts"), list) and base["parts"]:
            parts = base["parts"]
            first = parts[0]
            rest = (
                parts[1:]
                if isinstance(first, dict) and first.get("text_key") in ("approval.expired", "approval.relogin")
                else parts
            )
            return {"parts": [prefix, *rest]}
        return {"parts": [prefix, base]}

    async def _notify(self, task_id: str | None, body: dict[str, Any]) -> int:
        with transaction(self.conn):
            oid = self.notifier.enqueue(task_id, OutgoingKind.TEXT, body, purpose="notice", hold=True)
        await self.notifier.announce(oid)
        return oid

    async def _announce_reask(self, card_id: str | None) -> None:
        if card_id is None:
            return
        oid = self._reask_oids.pop(card_id, None)
        if oid is not None:
            await self.notifier.announce(oid)
        await self.cards.push("home.changed", {})

    def _latest_approved(self, action_id: int) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT card_id FROM approvals WHERE action_id=? AND status='approved' ORDER BY id DESC LIMIT 1",
            (action_id,),
        ).fetchone()
        if row is None:
            return None
        return self.approvals.for_card(row[0])

    def register(self, cards: CardService) -> None:
        """Bind answer handlers for this executor's card kind."""
        def in_txn(card: Card, option_id: str) -> list[int]:
            via = card.answered_via or "client"
            aid = card.data.get("action_id")
            if option_id == "approve":
                scope_ep = self._scope_epoch_in_txn(int(aid)) if aid is not None else None
                self.approvals.approve_in_txn(card.id, via, scope_epoch=scope_ep)
                return []
            if option_id == "edit":
                self.approvals.decide_in_txn(card.id, "edit", via)
                if aid is not None:
                    self._drop_payload(int(aid))
                oid = self.notifier.enqueue(
                    card.task_id, OutgoingKind.TEXT, {"text_key": "approval.edit_hint"}, purpose="notice", hold=True
                )
                return [oid]
            if option_id == "decline":
                self.approvals.decide_in_txn(card.id, "declined", via)
                if aid is not None:
                    self._drop_payload(int(aid))
                return []
            return []

        async def after_commit(card: Card, option_id: str) -> None:
            aid = card.data.get("action_id")
            if self.letgo is not None and card.task_id is not None and option_id in ("approve", "edit", "decline"):
                excerpt = None
                if aid is not None:
                    content = self.ledger.content_of(int(aid))
                    if isinstance(content, dict) and content.get("body"):
                        excerpt = str(content["body"])[:80]
                res = self.letgo.record_approval(card.task_id, clean=(option_id == "approve"), excerpt=excerpt)
                if inspect.isawaitable(res):
                    await res
            if option_id == "approve" and aid is not None:
                spawn(self.run(int(aid)), what=f"{self.kind}:{aid}")

        cards.on_answer(self.kind, in_txn, after_commit)

    def reask_in_txn(self, approval_id: int, void_reason: str, prefix: dict[str, Any]) -> str | None:
        """Void an approval, revert action to prepared, and open a fresh re-ask card with prefix."""
        with transaction(self.conn):
            ap = self.approvals.for_id(approval_id)
            if ap is None or ap["status"] not in ("pending", "approved"):
                return None
            aid = int(ap["action_id"])
            action = self.ledger.get(aid)
            if action["kind"] != self.kind or action["status"] != "approved":
                return None
            cur = self.conn.execute(
                "UPDATE approvals SET status='void', void_reason=?"
                " WHERE id=? AND status IN ('pending', 'approved')",
                (void_reason, approval_id),
            )
            if cur.rowcount != 1:
                return None
            if not self.ledger.back_to_prepared(aid):
                return None
            old_card = self.cards.get(ap["card_id"])
            prompt = self._build_reask_prompt(old_card, prefix)
            new_cid = new_card_id()
            new_apid = self.approvals.open_in_txn(aid, new_cid)
            new_data = {**old_card.data, "action_id": aid, "approval_id": new_apid}
            opts = [CardOption(o.id, label_key=o.label_key, label=o.label) for o in old_card.options]
            _, oid = self.cards.create_in_txn(
                old_card.task_id, old_card.kind, prompt, opts, data=new_data, card_id=new_cid
            )
            self._reask_oids[new_cid] = oid
            return new_cid

    def reask_expired_in_txn(self, approval_id: int) -> str | None:
        """Void an expired approval, revert action to prepared, and open a fresh re-ask card."""
        ap = self.approvals.for_id(approval_id)
        if ap is None:
            return None
        action = self.ledger.get(int(ap["action_id"]))
        why = reason_text(action.get("receipt"))
        return self.reask_in_txn(approval_id, "expired", {"text_key": "approval.expired", "params": {"why": why}})

    async def _pre_claim(self, action: dict[str, Any], approval: dict[str, Any]) -> Any:
        return None

    async def _handle_invalid_check(self, action: dict[str, Any], apid: int, reason: str) -> str:
        aid = int(action["id"])
        if reason == "paused":
            if apid not in self._paused_notified:
                self._paused_notified.add(apid)
                await self._notify(action["task_id"], {"text_key": "approval.held_paused"})
            return action["status"]
        if reason == "expired":
            with transaction(self.conn):
                new_cid = self.reask_expired_in_txn(apid)
            await self._announce_reask(new_cid)
            return self.ledger.get(aid)["status"]
        if reason == "relogin":
            with transaction(self.conn):
                new_cid = self.reask_in_txn(apid, "relogin", {"text_key": "approval.relogin"})
            await self._announce_reask(new_cid)
            return self.ledger.get(aid)["status"]
        if reason in ("used", "hold"):
            return self.ledger.get(aid)["status"]

        with transaction(self.conn):
            voided_cids = self.approvals.void_in_txn(apid, reason)
            if not voided_cids and action["status"] in ("prepared", "approved"):
                self.ledger.mark_void(aid, reason)
            open_cids = self.cards.void_ids_in_txn(voided_cids)
        if open_cids:
            await self.cards.announce_void(open_cids)
        self._drop_payload(aid)
        await self._notify(
            action["task_id"],
            {"text_key": "approval.void", "params": {"why": reason_text(reason)}},
        )
        return "void"

    async def run(self, action_id: int) -> str:
        lock = self._lock_for(action_id)
        async with lock:
            action = self.ledger.get(action_id)
            if action["kind"] != self.kind or action["status"] != "approved":
                return action["status"]
            ap = self._latest_approved(action_id)
            if ap is None:
                return action["status"]
            apid = int(ap["id"])

            err = self.approvals.check(apid) or self._extra_check(ap)
            if err is not None:
                return await self._handle_invalid_check(action, apid, err)

            pre = await self._pre_claim(action, ap)
            if isinstance(pre, tuple) and len(pre) == 2 and pre[0] == "__halt__":
                return str(pre[1])

            with transaction(self.conn):
                claim_err = self.approvals.claim_in_txn(apid, extra_check=self._extra_check)
            if claim_err is not None:
                return await self._handle_invalid_check(self.ledger.get(action_id), apid, claim_err)

            self._paused_notified.discard(apid)
            fresh_action = self.ledger.get(action_id)
            return await self._execute(fresh_action, apid, pre)

    async def _execute(self, action: dict[str, Any], approval_id: int, pre: Any) -> str:
        raise NotImplementedError

    def _retry_due(self, now: float, *, resume: bool = False) -> list[int]:
        return []

    async def sweep(self, *, resume: bool = False) -> int:
        """Expire stale approvals into re-ask cards, then dispatch due retries and orphaned starts."""
        ran = 0
        for apid in self.approvals.expired():
            ap = self.approvals.for_id(apid)
            if ap is None:
                continue
            action = self.ledger.get(int(ap["action_id"]))
            if action["kind"] != self.kind:
                continue
            with transaction(self.conn):
                new_cid = self.reask_expired_in_txn(apid)
            if new_cid is not None:
                await self._announce_reask(new_cid)
                ran += 1

        if self.settings.get("system.paused_all"):
            return ran
        self._paused_notified.clear()

        now = self.clock()
        due_ids = list(self._retry_due(now, resume=resume))
        for aid in due_ids:
            await self.run(aid)
            ran += 1

        rows = self.conn.execute(
            "SELECT a.id, ap.approved_at FROM actions a"
            " JOIN approvals ap ON ap.action_id = a.id"
            " WHERE a.kind=? AND a.status='approved' AND a.receipt IS NULL AND ap.status='approved'"
            " ORDER BY a.id",
            (self.kind,),
        ).fetchall()
        for aid, approved_at in rows:
            aid = int(aid)
            if aid in due_ids:
                continue
            if resume or (approved_at is not None and now - _parse_iso(approved_at) >= 60.0):
                await self.run(aid)
                ran += 1
        return ran

    async def _recover_sent(self, action: dict[str, Any]) -> None:
        self.ledger.mark_unknown(int(action["id"]))
        self._drop_payload(int(action["id"]))

    async def recover(self) -> int:
        """Run approved actions (subject to check/pause) and reconcile in-flight sent actions on startup."""
        count = 0
        for action in self.ledger.by_status((self.kind,), ("approved",)):
            await self.run(int(action["id"]))
            count += 1
        for action in self.ledger.by_status((self.kind,), ("sent",)):
            await self._recover_sent(action)
            count += 1
        return count

    def on_task_stopped_in_txn(self, task_id: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT ap.id, ap.action_id, ap.card_id FROM approvals ap"
            " JOIN actions a ON a.id = ap.action_id"
            " WHERE a.kind=? AND a.task_id=? AND ap.status IN ('pending', 'approved') ORDER BY ap.id",
            (self.kind, task_id),
        ).fetchall()
        with transaction(self.conn):
            cids = self.approvals._void_rows([(int(r[0]), int(r[1]), r[2]) for r in rows], "task_stopped")
            self.cards.void_ids_in_txn(cids)
            at = now_iso()
            self.conn.execute(
                "UPDATE actions SET status='void', receipt='task_stopped', updated_at=?"
                " WHERE kind=? AND task_id=? AND status IN ('prepared', 'approved')",
                (at, self.kind, task_id),
            )
            self.conn.execute(
                "UPDATE approvals SET stop_requested_at = COALESCE(stop_requested_at, ?)"
                " WHERE status='used' AND action_id IN (SELECT id FROM actions WHERE kind=? AND task_id=?)",
                (at, self.kind, task_id),
            )
        return cids

    def on_stop_all_in_txn(self) -> list[str]:
        with transaction(self.conn):
            cids = self.approvals.void_open_of_kind_in_txn(self.kind, "task_stopped")
            self.cards.void_ids_in_txn(cids)
            at = now_iso()
            self.conn.execute(
                "UPDATE actions SET status='void', receipt='task_stopped', updated_at=?"
                " WHERE kind=? AND status IN ('prepared', 'approved')",
                (at, self.kind),
            )
            self.conn.execute(
                "UPDATE approvals SET stop_requested_at = COALESCE(stop_requested_at, ?)"
                " WHERE status='used' AND action_id IN (SELECT id FROM actions WHERE kind=?)",
                (at, self.kind),
            )
        return cids
