"""Model spending records and durable per-request reservations.

只记账，不拦：没有每月上限，也没有单任务费用上限（2026-11-26 起）。"""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from megent.db import transaction
from megent.i18n import fmt_number, t
from megent.settings import InvalidSetting


def _utc_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _task_of(scope: str) -> str | None:
    return scope.removeprefix("task:") if scope.startswith("task:") else None


@dataclass(frozen=True)
class Price:
    input_per_mtok: float
    output_per_mtok: float
    currency: str
    estimated: bool

    def amount(self, input_tokens: int, output_tokens: int) -> float:
        return (input_tokens * self.input_per_mtok + output_tokens * self.output_per_mtok) / 1_000_000


@dataclass(frozen=True)
class Hold:
    id: int
    amount: float
    currency: str
    estimated: bool
    price: Price | None = field(default=None, compare=False, repr=False)


class Budget:
    def __init__(self, conn, settings, clock: Callable[[], float] = time.time):
        self.conn = conn
        self.settings = settings
        self.clock = clock

    def _now(self) -> str:
        return _utc_iso(datetime.fromtimestamp(self.clock(), timezone.utc))

    def month(self, at: float | None = None) -> str:
        return datetime.fromtimestamp(self.clock() if at is None else at).strftime("%Y-%m")

    def _month_bounds(self, at: float | None = None) -> tuple[str, str]:
        current = datetime.fromtimestamp(self.clock() if at is None else at)
        start = datetime(current.year, current.month, 1)
        next_year, next_month = (start.year + 1, 1) if start.month == 12 else (start.year, start.month + 1)
        # Convert each local midnight separately so DST changes don't shift the month boundary.
        return _utc_iso(start), _utc_iso(datetime(next_year, next_month, 1))

    def locked_currency(self) -> str | None:
        start, end = self._month_bounds()
        row = self.conn.execute(
            """SELECT currency FROM model_calls
               WHERE cost IS NOT NULL AND currency IS NOT NULL
                 AND ((at >= ? AND at < ?) OR EXISTS (
                   SELECT 1 FROM tasks WHERE id=model_calls.task_id
                   AND state NOT IN ('done','failed','cancelled')))
               UNION ALL
               SELECT currency FROM model_reservations WHERE status='held'
               LIMIT 1""", (start, end)).fetchone()
        return row[0] if row else None

    def currency(self) -> str:
        locked = self.locked_currency()
        if locked:
            return locked
        monthly = self.settings.get("budget.monthly")
        if monthly:
            return monthly["currency"]
        prices = self.settings.get("models.prices")
        return next((price["currency"] for price in prices.values()), "CNY")

    def check_currency_change(self, value: dict | None) -> None:
        locked = self.locked_currency()
        if locked and isinstance(value, dict) and value.get("currency") not in (None, locked):
            raise InvalidSetting(t("budget.currency_locked", currency=locked))

    def price_for(self, provider_id: str) -> Price:
        currency = self.currency()
        configured = self.settings.get("models.prices").get(provider_id)
        if configured and configured["currency"] == currency:
            return Price(configured["input_per_mtok"], configured["output_per_mtok"], currency, False)
        fallback = self.settings.get("budget.fallback_price")
        return Price(fallback["input_per_mtok"], fallback["output_per_mtok"], currency, True)

    def cost(self, provider_id: str, input_tokens: int, output_tokens: int) -> tuple[float, Price]:
        price = self.price_for(provider_id)
        return price.amount(input_tokens, output_tokens), price

    def spent(self) -> float:
        return self.conn.execute("SELECT COALESCE(SUM(cost),0) FROM model_calls WHERE at>=? AND at<?",
                                 self._month_bounds()).fetchone()[0]

    def held(self) -> float:
        return self.conn.execute(
            "SELECT COALESCE(SUM(amount),0) FROM model_reservations WHERE status='held' AND month=?",
            (self.month(),)).fetchone()[0]

    def task_cost(self, task_id: str) -> float:
        return self.conn.execute(
            """SELECT (SELECT COALESCE(SUM(cost),0) FROM model_calls WHERE task_id=?)
                      + (SELECT COALESCE(SUM(amount),0) FROM model_reservations
                         WHERE scope=? AND status='held')""", (task_id, f"task:{task_id}")).fetchone()[0]

    def reserve(self, scope: str, provider_id: str, input_tokens: int, max_output_tokens: int) -> Hold:
        """先按最多能花的记一笔"占用"，调用结束再结算成实际花费。从不拒绝。"""
        with transaction(self.conn):
            amount, price = self.cost(provider_id, input_tokens, max_output_tokens)
            row = self.conn.execute(
                """INSERT INTO model_reservations(scope,amount,currency,status,month,created_at)
                   VALUES(?,?,?,'held',?,?)""", (scope, amount, price.currency, self.month(), self._now()))
            return Hold(row.lastrowid, amount, price.currency, price.estimated, price)

    def mark_dispatched(self, hold: Hold) -> None:
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE model_reservations SET dispatched_at=? WHERE id=? AND status='held' AND dispatched_at IS NULL",
                (self._now(), hold.id))

    def _close(self, hold_id: int, status: str, reason: str | None = None) -> bool:
        return self.conn.execute(
            "UPDATE model_reservations SET status=?,closed_at=?,closed_reason=? WHERE id=? AND status='held'",
            (status, self._now(), reason, hold_id)).rowcount == 1

    def settle(self, hold: Hold, provider_id: str, input_tokens: int, output_tokens: int) -> float:
        with transaction(self.conn):
            if not self._close(hold.id, "settled"):
                return 0.0
            return (hold.price or self.price_for(provider_id)).amount(input_tokens, output_tokens)

    def release(self, hold: Hold) -> None:
        with transaction(self.conn):
            self._close(hold.id, "released")

    def record_attempt(self, hold: Hold, *, job: str, template_version: str, slot: str, provider: str,
                       model: str, input_tokens: int, output_tokens: int, cause: str | None) -> None:
        with transaction(self.conn):
            row = self.conn.execute(
                "SELECT scope,dispatched_at FROM model_reservations WHERE id=? AND status='held'",
                (hold.id,)).fetchone()
            if row is None:
                return
            ok = cause is None
            if ok:
                amount = self.settle(hold, provider, input_tokens, output_tokens)
            else:
                self.release(hold)
                amount = 0.0
            self.conn.execute(
                """INSERT INTO model_calls(job,template_version,slot,provider,model,input_tokens,
                           output_tokens,ok,cause,at,task_id,cost,currency,estimated)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (job, template_version, slot, provider, model, input_tokens, output_tokens, int(ok), cause,
                 row[1] or self._now(), _task_of(row[0]), amount, hold.currency, int(hold.estimated and ok)))

    def _recover(self, hold_id: int, scope: str, amount: float, currency: str, dispatched_at: str | None,
                 reason: str, *, job: str | None = None) -> tuple[int, int]:
        if dispatched_at is None:
            released = self._close(hold_id, "released", f"{reason}_before_dispatch")
            return int(released), 0
        if not self._close(hold_id, "settled", f"{reason}_unknown"):
            return 0, 0
        task_id = _task_of(scope)
        self.conn.execute(
            """INSERT INTO model_calls(job,template_version,slot,ok,cause,at,task_id,cost,currency,estimated)
               VALUES(?,?,?,0,?,?,?,?,?,1)""",
            (job or scope, "crash-recover" if reason == "crash" else "cancelled-recover",
             "work" if task_id else "background", f"{reason}_unknown",
             dispatched_at, task_id, amount, currency))
        return 0, 1

    def cancel(self, hold: Hold, *, job: str | None = None) -> None:
        with transaction(self.conn):
            row = self.conn.execute(
                "SELECT id,scope,amount,currency,dispatched_at FROM model_reservations WHERE id=? AND status='held'",
                (hold.id,)).fetchone()
            if row:
                self._recover(*row, "cancelled", job=job)

    def recover_after_crash(self) -> tuple[int, int]:
        released = settled = 0
        with transaction(self.conn):
            rows = self.conn.execute(
                "SELECT id,scope,amount,currency,dispatched_at FROM model_reservations WHERE status='held'").fetchall()
            for row in rows:
                num_released, num_settled = self._recover(*row, "crash")
                released += num_released
                settled += num_settled
        return released, settled

    @staticmethod
    def _money(amount: float, currency: str) -> str:
        return t("cost.money", amount=fmt_number(amount, decimals=2), currency=currency)

    def status(self) -> dict:
        currency = self.currency()
        estimated = self.conn.execute(
            "SELECT 1 FROM model_calls WHERE estimated=1 AND at>=? AND at<? LIMIT 1",
            self._month_bounds()).fetchone() is not None
        return {"spent": self._money(self.spent(), currency), "limit": None, "estimated": estimated}

    def task_spend(self, task_id: str) -> str:
        used, currency, estimated = self.conn.execute(
            "SELECT COALESCE(SUM(cost),0),MIN(currency),MAX(estimated) FROM model_calls WHERE task_id=? AND cost IS NOT NULL",
            (task_id,)).fetchone()
        return self._money(used, currency or self.currency()) + (t("budget.estimated") if estimated else "")
