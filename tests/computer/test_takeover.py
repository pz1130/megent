import asyncio
import pytest
from megent.computer.takeover import TakeoverService
from megent.harness.pause import PauseService
from tests.computer.conftest import prep_submit, settle


@pytest.fixture
async def tk(ap, conn, tasks, settings):
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    woke = []
    pause = PauseService(conn, tasks, settings, ctx.notifier, wake=lambda: woke.append(1))
    async def no_sleep(_):
        await asyncio.sleep(0)
    svc = TakeoverService(conn, tasks, pause, hold, ctx.notifier, [act_ex, up_ex], api, sleep=no_sleep)
    return svc, pause, ap, woke


async def test_takeover_pauses_and_only_handback_resumes(tk, tasks):
    svc, pause, ap_env, woke = tk
    lease, api = ap_env[8], ap_env[6]
    assert await svc.takeover(None, "user") == "computer.taken_over"
    t = tasks.get(lease.task_id)
    assert t.state.value == "paused" and t.pause_reason == "computer_takeover" and api.token is None
    assert not await pause.continue_task(lease.task_id)                 # 单独"继续"放不开
    await pause.continue_all()
    assert tasks.get(lease.task_id).state.value == "paused"            # "全部继续"也放不开
    assert await svc.handback(None) == "computer.handed_back"
    assert tasks.get(lease.task_id).state.value != "paused" and api.token and woke


async def test_handback_runs_approved_actions_before_waking(tk, tasks):
    svc, pause, ap_env, woke = tk
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap_env
    await prep_submit(ap_env)
    card = cards.open_cards()[0]
    await svc.takeover(None, "user")
    await cards.answer(card.id, "approve", "client"); await settle()
    assert api.events == []
    order = []
    orig_wake = pause.wake
    pause.wake = lambda: order.append(("wake", len(api.events)))
    await svc.handback(None)
    assert api.events[-1][0] == "click" and order == [("wake", 1)]   # 先点、再唤醒


async def test_handback_waits_for_hands_off_then_fails_back_to_takeover(tk, tasks):
    svc, pause, ap_env, woke = tk
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap_env
    await prep_submit(ap_env)
    card = cards.open_cards()[0]
    await svc.takeover(None, "user")
    await cards.answer(card.id, "approve", "client"); await settle()
    t = {"now": 0.0}
    svc.clock = lambda: t["now"]
    async def tick(_):
        t["now"] += 0.5
    svc.sleep = tick
    api.idle = 1.0                                         # Alex 一直在动
    assert await svc.handback(None) == "computer.handback_still_active"
    assert hold.row().state == "takeover" and api.token is None and api.events == []
    assert tasks.get(lease.task_id).pause_reason == "computer_takeover" and not woke
    assert humans == []                                    # 交还中不触发自动接手
    api.idle = 999.0
    assert await svc.handback(None) == "computer.handed_back" and api.events[-1][0] == "click"


async def test_auto_takeover_on_human_input(tk, tasks):
    svc, pause, ap_env, woke = tk
    lease = ap_env[8]
    await svc.auto(lease.task_id)
    assert tasks.get(lease.task_id).pause_reason == "computer_takeover"


async def test_handback_blocked_under_pause_all(tk, tasks):
    svc, pause, ap_env, woke = tk
    await svc.takeover(None, "user")
    await pause.pause_all()
    assert await svc.handback(None) == "task.continue_blocked_all"


async def test_executor_aborts_handback_without_wake(tk, tasks):
    svc, _, env, woke = tk
    tid = env[8].task_id
    await svc.takeover(tid, "user")

    class AbortingExecutor:
        async def run_task(self, task_id):
            await svc.hold.abort_handback(task_id)

    svc.executors = [AbortingExecutor()]
    assert await svc.handback(tid) == "computer.handback_still_active"
    assert tasks.get(tid).pause_reason == "computer_takeover"
    assert not woke


async def test_nonowner_takeover_is_refused(tk):
    svc, _, _, _ = tk
    assert await svc.takeover("other", "user") == "computer.nothing_to_handback"


async def test_pause_all_during_executor_never_wakes(tk):
    svc, pause, env, woke = tk
    tid = env[8].task_id
    await svc.takeover(tid, "user")

    class PauseAll:
        async def run_task(self, task_id):
            await pause.pause_all()

    svc.executors = [PauseAll()]
    assert await svc.handback(tid) == "task.continue_blocked_all"
    assert svc.hold.row().state == "takeover" and not woke
