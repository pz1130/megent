import asyncio
from types import SimpleNamespace

import pytest
from megent.harness.budget import Budget
from megent.models.catalog import Slot
from megent.models.gateway import ModelGateway
from megent.tasks.store import TaskState
from tests.fakes import FakeKeychain, ScriptedModel, UsageModel, http_error
from agentscope.message import TextBlock

@pytest.fixture
def stack(conn, history, tasks, settings):
    settings.set("models.providers", [{"id": "anthropic", "kind": "anthropic",
                                      "context_size": 100000, "base_url": None}])
    settings.set("models.slots", {"work": {"provider": "anthropic", "model": "m"},
                                  "background": None, "screen": None})
    model = ScriptedModel()
    model_gw = ModelGateway(tasks, history, settings, FakeKeychain({"model:anthropic": "k" * 20}),
                            model_factory=lambda *args, **kwargs: model)

    def submit(text):
        return tasks.create(history.new_session("pending"), text, "client")

    return SimpleNamespace(conn=conn, tasks=tasks, model=model, model_gw=model_gw, submit=submit)


@pytest.fixture
def budget(conn, settings):
    settings.set("budget.monthly", {"amount": 10, "currency": "CNY"})
    settings.set("models.prices", {"anthropic": {"input_per_mtok": 20, "output_per_mtok": 100, "currency": "CNY"}})
    return Budget(conn, settings)

def test_reservation_counts_input_and_max_output(budget):
    h = budget.reserve("task:t", "anthropic", 100_000, 8192)
    assert h.amount == pytest.approx(100_000 / 1e6 * 20 + 8192 / 1e6 * 100)
    assert budget.held() == pytest.approx(h.amount) and not h.estimated

def test_reservations_never_refuse_even_past_the_old_monthly_amount(budget, conn):
    """只记账不拦：旧的每月金额（这里 10 元）不再挡调用"""
    budget.reserve("task:a", "anthropic", 300_000, 0)                     # 6 元
    budget.reserve("task:b", "anthropic", 300_000, 0)                     # 再 6 元，过了 10 也照样记
    assert budget.held() == pytest.approx(12.0)

def test_settle_and_release(budget):
    h = budget.reserve("task:a", "anthropic", 1000, 8192)
    assert budget.settle(h, "anthropic", 1000, 100) == pytest.approx(1000 / 1e6 * 20 + 100 / 1e6 * 100)
    h2 = budget.reserve("task:a", "anthropic", 1000, 8192)
    budget.release(h2)
    assert budget.held() == 0

def test_currency_cannot_change_under_existing_costs_or_holds(budget, conn, settings):
    """本月已有 CNY 花费或还有没结算的预留时，不能把上限改成 USD（否则 20 元会被当成 20 美元加）。"""
    from megent.settings import InvalidSetting
    assert budget.locked_currency() is None
    budget.check_currency_change({"amount": 50, "currency": "USD"})        # 什么都没花过：可以改
    h = budget.reserve("task:a", "anthropic", 1000, 0)                     # 有一笔没结算的
    assert budget.locked_currency() == "CNY"
    with pytest.raises(InvalidSetting) as e:
        budget.check_currency_change({"amount": 50, "currency": "USD"})
    assert "CNY" in str(e.value)
    budget.check_currency_change({"amount": 50, "currency": "CNY"})        # 只改金额可以
    budget.settle(h, "anthropic", 1000, 0)
    conn.execute("INSERT INTO model_calls (job, template_version, slot, ok, at, cost, currency) "
                 "VALUES ('task:x', 'v', 'work', 1, strftime('%Y-%m-%dT%H:%M:%fZ','now'), 20, 'CNY')")
    with pytest.raises(InvalidSetting):                                    # 结算完了，本月还有花费
        budget.check_currency_change({"amount": 50, "currency": "USD"})
    conn.execute("UPDATE model_calls SET at='2000-01-01T00:00:00Z'")       # 都是以前月份、没有进行中的任务
    assert budget.locked_currency() is None
    budget.check_currency_change({"amount": 50, "currency": "USD"})

def test_crash_after_reserve_is_settled_on_restart(budget, conn, settings):
    """预留后崩溃 → 重启：还没发请求的放掉；发出去了、结果不明的按预留全额记成花费。上个月留下的也收尾。"""
    a = budget.reserve("task:a", "anthropic", 300_000, 0)                 # 6 元，还没发请求就崩了
    b = budget.reserve("task:b", "anthropic", 100_000, 0)                 # 2 元，请求已经发出去
    budget.mark_dispatched(b)
    conn.execute("UPDATE model_reservations SET month='2026-10' WHERE id=?", (a.id,))
    b2 = Budget(conn, settings)                                           # 重启
    assert b2.recover_after_crash() == (1, 1)
    assert b2.held() == 0 and b2.task_cost("a") == 0
    assert b2.spent() == pytest.approx(2.0) and b2.task_cost("b") == pytest.approx(2.0)
    assert dict(conn.execute("SELECT id, closed_reason FROM model_reservations")) == {
        a.id: "crash_before_dispatch", b.id: "crash_unknown"}
    assert b2.recover_after_crash() == (0, 0)
    b2.reserve("task:c", "anthropic", 300_000, 0)                         # 6 元：放掉的那 6 元又能用了

def test_unpriced_provider_uses_fallback_and_is_estimated(budget):
    p = budget.price_for("deepseek")
    assert p.estimated and (p.input_per_mtok, p.output_per_mtok) == (110, 550) and p.currency == "CNY"

def test_task_cost_counts_spent_and_held(budget, conn):
    conn.execute("INSERT INTO model_calls (job, template_version, slot, ok, at, cost, currency, task_id) "
                 "VALUES ('task:t', 'v', 'work', 1, strftime('%Y-%m-%dT%H:%M:%fZ','now'), 0.5, 'CNY', 't')")
    budget.reserve("task:t", "anthropic", 10_000, 0)                      # 0.2
    budget.reserve("task:t", "anthropic", 100_000, 0)                     # 2.0：没有单任务上限
    assert budget.task_cost("t") == pytest.approx(2.7)

def test_status_has_no_limit(budget):
    status = budget.status()
    assert status["limit"] is None and status["spent"].startswith("0")

async def test_gateway_reserves_settles_and_logs(stack, budget):
    model = UsageModel([("ok", [TextBlock(text="好")])], usage=(1000, 200))
    stack.model_gw._factory = lambda cfg, name, key, **kw: model
    stack.model_gw._budget = budget
    task = stack.submit("hi")
    stack.tasks.transition(task.id, TaskState.RUNNING, "s")
    lease = stack.tasks.issue_lease(task.id)
    await stack.model_gw.call(lease, Slot.WORK, task.session_id, "r", "stage1-1", [], None, None)
    row = stack.conn.execute("SELECT task_id, cost, currency, estimated FROM model_calls WHERE job=?",
                             (f"task:{task.id}",)).fetchone()
    assert row[0] == task.id and row[1] == pytest.approx(1000 / 1e6 * 20 + 200 / 1e6 * 100) and row[2:] == ("CNY", 0)
    assert budget.held() == 0

async def test_gateway_calls_even_after_large_spend(stack, budget):
    model = UsageModel([("ok", [TextBlock(text="好")])], usage=(1000, 200))
    stack.model_gw._factory = lambda cfg, name, key, **kw: model
    stack.model_gw._budget = budget
    stack.conn.execute("INSERT INTO model_calls (job, template_version, slot, ok, at, cost, currency) "
                       "VALUES ('task:x', 'v', 'work', 1, strftime('%Y-%m-%dT%H:%M:%fZ','now'), 10, 'CNY')")
    task = stack.submit("hi")
    stack.tasks.transition(task.id, TaskState.RUNNING, "s")
    lease = stack.tasks.issue_lease(task.id)
    await stack.model_gw.call(lease, Slot.WORK, task.session_id, "r", "stage1-1", [], None, None)
    assert len(model.calls) == 1

async def test_cancelled_call_does_not_leave_a_hold(stack, budget):
    model = UsageModel([("hang", 30)])
    stack.model_gw._factory = lambda cfg, name, key, **kw: model
    stack.model_gw._budget = budget
    task = stack.submit("hi")
    stack.tasks.transition(task.id, TaskState.RUNNING, "s")
    lease = stack.tasks.issue_lease(task.id)
    call = asyncio.create_task(stack.model_gw.call(lease, Slot.WORK, task.session_id, "r", "stage1-1", [], None, None))
    for _ in range(200):
        if model.calls:
            break
        await asyncio.sleep(0.01)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert budget.held() == 0
    assert stack.conn.execute("SELECT status, closed_reason FROM model_reservations").fetchone() == ("settled", "cancelled_unknown")
    assert stack.conn.execute("SELECT ok, estimated FROM model_calls WHERE job=?", (f"task:{task.id}",)).fetchone() == (0, 1)

def test_closing_a_hold_twice_is_a_no_op(budget, conn):
    h = budget.reserve("task:a", "anthropic", 1000, 8192)
    budget.release(h)
    assert budget.settle(h, "anthropic", 1000, 100) == 0.0                 # 已经放掉的不再结算
    budget.release(h)
    assert conn.execute("SELECT status FROM model_reservations").fetchone()[0] == "released"
    assert budget.spent() == 0

async def test_cancel_during_retry_backoff_does_not_charge_the_released_hold(stack, budget):
    """第一次 503，退避等待期间你说了"停"：上一圈的预留已经放掉，不能再按全额记一次（第 22 轮审阅）。"""
    err = http_error(503)
    model = UsageModel([("error", err), ("ok", [TextBlock(text="不会走到这里")])])
    stack.model_gw._factory = lambda cfg, name, key, **kw: model
    stack.model_gw._budget = budget
    sleeping = asyncio.Event()
    async def slow_sleep(s):
        sleeping.set()
        await asyncio.sleep(3600)
    stack.model_gw._sleep = slow_sleep
    task = stack.submit("hi")
    stack.tasks.transition(task.id, TaskState.RUNNING, "s")
    lease = stack.tasks.issue_lease(task.id)
    call = asyncio.create_task(stack.model_gw.call(lease, Slot.WORK, task.session_id, "r", "stage1-1", [], None, None))
    await asyncio.wait_for(sleeping.wait(), 5)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert budget.held() == 0 and budget.spent() == 0
    assert stack.conn.execute("SELECT status, closed_reason FROM model_reservations").fetchall() == [("released", None)]
    assert stack.conn.execute("SELECT ok, cost FROM model_calls WHERE job=?", (f"task:{task.id}",)).fetchall() == [(0, 0)]

async def test_background_calls_are_recorded_not_blocked(conn, settings, redactor, budget):
    from megent.models.background import BackgroundModel
    settings.set("models.providers", [{"id": "anthropic", "kind": "anthropic", "context_size": 100000, "base_url": None}])
    settings.set("models.slots", {"work": {"provider": "anthropic", "model": "m"}, "background": None, "screen": None})
    conn.execute("INSERT INTO model_calls (job, template_version, slot, ok, at, cost, currency) "
                 "VALUES ('task:x', 'v', 'work', 1, strftime('%Y-%m-%dT%H:%M:%fZ','now'), 10, 'CNY')")
    model = UsageModel([("ok", [TextBlock(text="{}")])])
    bg = BackgroundModel(conn, settings, FakeKeychain({"model:anthropic": "k" * 20}), redactor,
                         model_factory=lambda cfg, name, key, **kw: model, budget=budget)
    await bg.complete("extract:1", "extract-1", "s", "u")
    assert len(model.calls) == 1
    assert conn.execute("SELECT COUNT(*) FROM model_calls WHERE job='extract:1'").fetchone()[0] == 1

