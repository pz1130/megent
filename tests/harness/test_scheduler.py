import asyncio
import pytest
from megent.harness import limits
from megent.harness.scheduler import LaneScheduler, may_use_reserved
from megent.tasks.store import Origin, TaskState as S

class Gate:
    """假的 run_one：任务一开始就转 RUNNING，等测试放行才结束。"""
    def __init__(self, tasks):
        self.tasks, self.started, self.release = tasks, [], {}
    async def __call__(self, task, lane):
        self.tasks.transition(task.id, S.RUNNING, "start")
        self.started.append((task.id, lane))
        ev = self.release.setdefault(task.id, asyncio.Event())
        await ev.wait()
        self.tasks.transition(task.id, S.CANCELLED, "test")

def mk(tasks, history, title, **kw):
    return tasks.create(history.new_session("pending"), title, "client", **kw)

async def settle():
    for _ in range(20):
        await asyncio.sleep(0)

async def run(sched):
    wake = asyncio.Event()
    loop = asyncio.create_task(sched.run_forever(wake))
    return loop, wake

async def test_two_work_lanes_then_reserved_for_user(tasks, history, settings):
    gate = Gate(tasks)
    sched = LaneScheduler(tasks, settings, gate)
    a, b, c = (mk(tasks, history, n) for n in "abc")
    loop, wake = await run(sched)
    await settle()
    assert [x[1] for x in gate.started] == ["work", "work", "reserved"]
    d = mk(tasks, history, "d"); wake.set(); await settle()
    assert len(gate.started) == 3                       # 名额都满了，d 排着
    gate.release[a.id].set(); await settle()
    assert gate.started[-1] == (d.id, "work")
    loop.cancel()

async def test_scheduled_cannot_take_reserved_but_user_behind_it_can(tasks, history, settings):
    gate = Gate(tasks)
    sched = LaneScheduler(tasks, settings, gate)
    for n in "ab":
        mk(tasks, history, n, origin=Origin.SCHEDULED)
    s3 = mk(tasks, history, "s3", origin=Origin.SCHEDULED)
    u = mk(tasks, history, "你派的")
    loop, wake = await run(sched)
    await settle()
    started = dict(gate.started)
    assert started[u.id] == "work" and s3.id not in started   # 你派的排在定时任务前面
    loop.cancel()

async def test_two_scheduled_running_user_task_starts_immediately(tasks, history, settings):
    gate = Gate(tasks)
    sched = LaneScheduler(tasks, settings, gate)
    mk(tasks, history, "s1", origin=Origin.SCHEDULED); mk(tasks, history, "s2", origin=Origin.SCHEDULED)
    loop, wake = await run(sched)
    await settle()
    u = mk(tasks, history, "急活"); wake.set(); await settle()
    assert (u.id, "reserved") in gate.started
    loop.cancel()

async def test_answered_scheduled_task_may_use_reserved(tasks, history):
    s = mk(tasks, history, "s", origin=Origin.SCHEDULED)
    assert not may_use_reserved(tasks.get(s.id))
    tasks.set_priority(s.id, 1)                         # 重启后自动接着做：只优先排队
    assert not may_use_reserved(tasks.get(s.id))
    tasks.set_priority(s.id, 2)                         # 你回答了它的问题
    assert may_use_reserved(tasks.get(s.id))

async def test_restart_resumed_scheduled_task_leaves_reserved_lane_for_user(tasks, history, settings):
    """重启后两个普通名额满了，自动接着做的定时任务不占留给你的名额；你新派的急活马上开始。"""
    gate = Gate(tasks)
    sched = LaneScheduler(tasks, settings, gate)
    mk(tasks, history, "s1", origin=Origin.SCHEDULED); mk(tasks, history, "s2", origin=Origin.SCHEDULED)
    loop, wake = await run(sched)
    await settle()
    assert [x[1] for x in gate.started] == ["work", "work"]      # 两个普通名额满了
    s3 = mk(tasks, history, "s3", origin=Origin.SCHEDULED)
    tasks.set_priority(s3.id, 1)                        # Resumer.continue_interrupted 设的
    wake.set(); await settle()
    assert s3.id not in dict(gate.started)              # 只优先排队，不占留给你的名额
    u = mk(tasks, history, "急活"); wake.set(); await settle()
    assert (u.id, "reserved") in gate.started
    loop.cancel()

async def test_quarantine_and_pause_all_start_nothing(tasks, history, settings):
    gate = Gate(tasks)
    sched = LaneScheduler(tasks, settings, gate)
    mk(tasks, history, "a")
    settings.set("system.paused_all", {"by": "user", "reason": "pause_all", "at": "x"})
    assert sched.pick() is None
    settings.set("system.paused_all", None)
    settings.set("system.quarantine", True)
    assert sched.pick() is None

async def test_run_records_lane_and_end_reason(stack):
    from agentscope.message import TextBlock
    stack.model.script = [("ok", [TextBlock(text="好")])]
    task = await stack.submit("hi")
    await stack.runner.run_one(task, "reserved")
    row = stack.conn.execute("SELECT lane, end_reason FROM task_runs WHERE task_id=?", (task.id,)).fetchone()
    assert row == ("reserved", "legacy_done")
    assert stack.tasks.get(task.id).state is S.DONE
    assert stack.conn.execute("SELECT work_model FROM tasks WHERE id=?", (task.id,)).fetchone()[0] == "anthropic/m1"

async def test_cancelling_loop_cancels_and_finishes_running_jobs(tasks, history, settings, conn):
    finished = []
    class G(Gate):
        async def __call__(self, task, lane):
            rid = self.tasks.start_run(task.id, 1, lane)
            try:
                await super().__call__(task, lane)
            finally:
                self.tasks.end_run(rid, "restart"); finished.append(task.id)
    gate = G(tasks)
    sched = LaneScheduler(tasks, settings, gate)
    a = mk(tasks, history, "a")
    loop, wake = await run(sched)
    await settle()
    assert gate.started
    loop.cancel()
    await asyncio.gather(loop, return_exceptions=True)
    assert finished == [a.id]
    assert conn.execute("SELECT ended_at FROM task_runs WHERE task_id=?", (a.id,)).fetchone()[0] is not None

async def test_raising_job_frees_lane_and_calls_on_error(tasks, history, settings):
    errors, started = [], []
    async def run_one(task, lane):
        started.append(task.id)
        if len(started) == 1:
            raise RuntimeError("boom")
        tasks.transition(task.id, S.RUNNING, "start")
        await asyncio.Event().wait()
    async def on_error(tid, exc):
        errors.append(tid); tasks.transition(tid, S.FAILED, "x"); return True
    sched = LaneScheduler(tasks, settings, run_one, work_lanes=1, reserved_lanes=0, on_error=on_error)
    a = mk(tasks, history, "a"); b = mk(tasks, history, "b")
    loop, wake = await run(sched)
    await settle()
    assert errors == [a.id] and started == [a.id, b.id]
    loop.cancel(); await asyncio.gather(loop, return_exceptions=True)
