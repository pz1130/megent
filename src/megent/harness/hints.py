"""系统暂停的原因消除后，提示一次"可以继续"（第 7.6、7.9 节）。只提示，不替用户继续。"""
import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from megent.db import now_iso, transaction
from megent.harness import limits
from megent.i18n import t
from megent.logs import log_event
from megent.models.catalog import Slot
from megent.outbox import OutgoingKind

log = logging.getLogger(__name__)
CONFIG_CAUSES = frozenset({"slot_unset", "provider_missing", "key_missing", "keychain_locked"})


class ResumeHints:
    def __init__(self, conn, tasks, settings, notifier, budget, model_gw,
                 slot_ready: Callable[[], Awaitable[bool]]):
        self.conn, self.tasks, self.settings, self.notifier = conn, tasks, settings, notifier
        self.budget, self.model_gw, self.slot_ready = budget, model_gw, slot_ready
        self._last_probe = float("-inf")                 # time.monotonic()；上次试模型的时间

    def _unhinted(self, reason: str, kind: str) -> list[str]:
        """这个理由下暂停着、而且自暂停那一刻起还没提示过 kind 的任务。"""
        out = []
        for task in self.tasks.paused():
            if task.pause_reason != reason:
                continue
            paused_at = self.conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM task_events WHERE task_id=? AND to_state='paused' "
                "AND reason NOT LIKE 'hint:%'",
                (task.id,)).fetchone()[0]
            hinted = self.conn.execute(
                "SELECT 1 FROM task_events WHERE task_id=? AND reason=? AND id>?",
                (task.id, f"hint:{kind}", paused_at)).fetchone()
            if hinted is None:
                out.append(task.id)
        return out

    async def _tell(self, kind: str, task_ids: list[str]) -> None:
        with transaction(self.conn):
            now = now_iso()
            for tid in task_ids:
                self.conn.execute(
                    "INSERT INTO task_events (task_id, from_state, to_state, reason, at) VALUES (?,?,?,?,?)",
                    (tid, "paused", "paused", f"hint:{kind}", now))
            oid = self.notifier.enqueue(None, OutgoingKind.TEXT, {
                "text_key": "task.can_continue", "params": {"what": t(f"hint.what.{kind}")}}, purpose="notice")
        await self.notifier.announce(oid)

    async def check_once(self) -> list[str]:
        told = []
        paused_all = self.settings.get("system.paused_all")
        # 以前额度用完会全部暂停；现在不拦了，留下的这种暂停直接提示可以继续
        if paused_all and paused_all.get("reason") == "budget_exhausted":
            ids = self._unhinted("budget_exhausted", "budget")
            if ids:
                await self._tell("budget", ids)
                told.append("budget")
        ids = self._unhinted("model_failing", "model")
        if ids and not paused_all and time.monotonic() - self._last_probe >= limits.MODEL_PROBE_EVERY_S:
            self._last_probe = time.monotonic()
            if await self.model_gw.probe(Slot.WORK):
                await self._tell("model", ids)
                told.append("model")
        ids = self._unhinted("config_missing", "config")
        if ids and await self.slot_ready():
            await self._tell("config", ids)
            told.append("config")
        return told

    async def run_forever(self, interval_s: float = 60.0) -> None:
        while True:
            try:
                await self.check_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_event(log, "hints.check_failed", error_type=type(exc).__name__)
            await asyncio.sleep(interval_s)
