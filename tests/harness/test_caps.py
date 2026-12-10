import asyncio
import json
from types import SimpleNamespace

import pytest
from agentscope.message import TextBlock, ToolCallBlock
from megent.harness.budget import Budget
from megent.harness.calls import StepGate, ToolCallLog
from megent.harness.plan import PlanStore
from megent.harness.pause import PauseService
from megent.harness.caps import CapGuard
from megent.harness.turns import Parked
from megent.models.catalog import Slot
from megent.models.gateway import ModelGateway
from megent.outbox import Notifier, render_text
from megent.tasks.store import TaskState as S
from tests.control.conftest import harness2, stack
from tests.fakes import FakeKeychain, FakeTool, UsageModel


@pytest.fixture
def harness2_caps(harness2, conn, tasks, settings, home):
    h = harness2
    pause = PauseService(conn, tasks, settings, h.notifier, wake=h.wakeup.set)
    guard = CapGuard(conn, tasks, settings, h.calls, h.plans, h.notifier, home, pause)
    pause.on_cap_continue = guard.on_continue
    h.api.pause = pause
    h.model_gw._gate.add_check(guard.check)
    h.api.turns.add_step_hook(guard.step_hook)
    budget = Budget(conn, settings)
    h.model_gw._budget = budget
    return SimpleNamespace(**vars(h), pause=pause, guard=guard, home=home, budget=budget)


@pytest.fixture
def cap_context(conn, tasks, settings, history, home):
    async def push(method, params):
        pass

    notifier = Notifier(conn, lambda: ["client"], push)
    calls, plans = ToolCallLog(conn), PlanStore(conn)
    pause = PauseService(conn, tasks, settings, notifier, wake=lambda: None)
    guard = CapGuard(conn, tasks, settings, calls, plans, notifier, home, pause)
    pause.on_cap_continue = guard.on_continue
    gate = StepGate(tasks)
    gate.add_check(guard.check)
    task = tasks.create(history.new_session("pending"), "报告", "client", prompt_version="stage2-1",
                        caps={"cost": 10, "minutes": 60, "tool_calls": 5})
    tasks.transition(task.id, S.RUNNING, "start")
    return SimpleNamespace(task=task, lease=tasks.issue_lease(task.id), calls=calls, guard=guard, gate=gate,
                           pause=pause, plans=plans)


def bash(i):
    return ("ok", [ToolCallBlock(id=f"c{i}", name="Bash", input='{"file_path": "x"}')])

async def test_no_model_call_after_task_cap_reached(harness2_caps):
    h = harness2_caps
    h.registry.tool = FakeTool(text="ok")
    task = await h.submit("跑三次")
    h.tasks.set_caps(task.id, {"cost": 100, "minutes": 60, "tool_calls": 3})
    (h.home.task_dirs(task.id).work / "半成品.xlsx").write_text("x")
    h.model.script = [bash(i) for i in range(10)]
    state = await h.runner.run_one(h.tasks.get(task.id))
    assert state is S.PAUSED and h.tasks.get(task.id).pause_reason == "cap_tool_calls"
    assert len(h.model.calls) == 3                       # 第 3 次工具调用之后，第 4 次模型调用前就停了
    texts = [render_text(i["body"]) for i in h.outgoing if i.get("body") and "text" in str(i["body"])]
    assert any("工具调用次数上限（3/3）" in t for t in texts)
    # 撞上限不再把工作目录发出来：半成品留在任务里
    assert not h.conn.execute("SELECT 1 FROM outgoing WHERE task_id=? AND kind='file'", (task.id,)).fetchone()
    assert (h.home.task_dirs(task.id).work / "半成品.xlsx").exists()

async def test_cost_never_pauses_a_task(harness2_caps):
    """费用只记账：花过了旧的单任务费用上限也照样往下跑"""
    h = harness2_caps
    task = await h.submit("贵的活")
    h.tasks.set_caps(task.id, {"cost": 10, "minutes": 60, "tool_calls": 100})
    h.conn.execute("INSERT INTO model_calls (job, template_version, slot, ok, at, cost, currency, task_id) "
                   "VALUES (?, 'v', 'work', 1, strftime('%Y-%m-%dT%H:%M:%fZ','now'), 99, 'CNY', ?)",
                   (f"task:{task.id}", task.id))
    h.model.script = [("ok", [ToolCallBlock(id="d", name="Deliver", input=json.dumps({"unverified": ["做完了"]}))])]
    await h.runner.run_one(h.tasks.get(task.id))
    assert h.tasks.get(task.id).pause_reason != "cap_cost"
    assert len(h.model.calls) == 1
    assert not h.conn.execute("SELECT 1 FROM cap_events WHERE task_id=? AND cap='cost'", (task.id,)).fetchone()

async def test_wrap_up_note_once_at_80_percent(harness2_caps):
    h = harness2_caps
    h.registry.tool = FakeTool(text="ok")
    task = await h.submit("跑")
    h.tasks.set_caps(task.id, {"cost": 100, "minutes": 60, "tool_calls": 5})
    h.model.script = [bash(i) for i in range(4)] + [("ok", [ToolCallBlock(id="d", name="Deliver",
                      input=json.dumps({"unverified": ["跑了 4 次"]}))])]
    await h.runner.run_one(h.tasks.get(task.id))
    notes = [e.content["text"] for e in h.history.path_to_root(task.session_id) if e.kind.value == "system_note"]
    assert sum("快到上限了" in n for n in notes) == 1

def hit(h, task_id, cap, limit):
    h.conn.execute("INSERT INTO cap_events (task_id, cap, limit_value, level, at) VALUES (?, ?, ?, 100, 'x')",
                   (task_id, cap, limit))

async def test_continue_after_user_repause_still_doubles_the_hit_cap(harness2_caps):
    h = harness2_caps
    task = await h.submit("x")
    h.tasks.set_caps(task.id, {"cost": 100, "minutes": 60, "tool_calls": 3})
    hit(h, task.id, "tool_calls", 3)
    await h.pause.pause_task(task.id, by="system", reason="cap_tool_calls")
    await h.pause.pause_task(task.id)                         # 你又单独暂停了它
    assert h.tasks.get(task.id).pause_reason == "user"
    assert await h.pause.continue_task(task.id) is True
    assert h.tasks.get(task.id).caps["tool_calls"] == 6
    await h.pause.pause_task(task.id)
    await h.pause.continue_task(task.id)                      # 新上限 6 没撞过：不再翻倍
    assert h.tasks.get(task.id).caps["tool_calls"] == 6

async def test_continue_doubles_the_hit_cap(harness2_caps):
    h = harness2_caps
    task = await h.submit("x")
    h.tasks.set_caps(task.id, {"cost": 100, "minutes": 60, "tool_calls": 3})
    hit(h, task.id, "tool_calls", 3)
    await h.pause.pause_task(task.id, by="system", reason="cap_tool_calls")
    await h.pause.continue_all()
    assert h.tasks.get(task.id).caps["tool_calls"] == 6 and h.tasks.get(task.id).state is S.QUEUED

async def test_continue_all_with_cap_sets_the_hit_cap(harness2_caps):
    """"继续，上限提到 50"没说任务名：走 continue_all，cap 不能丢成"翻倍"（第 22 轮审阅）。"""
    h = harness2_caps
    task = await h.submit("x")
    h.tasks.set_caps(task.id, {"cost": 100, "minutes": 60, "tool_calls": 3})
    hit(h, task.id, "tool_calls", 3)
    await h.pause.pause_task(task.id, by="system", reason="cap_tool_calls")
    await h.pause.continue_all(cap=50)
    assert h.tasks.get(task.id).caps["tool_calls"] == 50 and h.tasks.get(task.id).state is S.QUEUED

async def test_legacy_task_not_capped(harness2_caps):
    h = harness2_caps
    t = h.tasks.create(h.history.new_session("pending"), "老", "client", prompt_version="stage1-1")
    h.tasks.transition(t.id, S.RUNNING, "s")
    await h.guard.check(h.tasks.issue_lease(t.id))        # 不抛


async def test_direct_cap_pauses_without_files_and_resumes(conn, tasks, history, home, cap_context):
    ctx = cap_context
    task, lease = ctx.task, ctx.lease
    work = home.task_dirs(task.id).work
    (work / "draft.txt").write_text("partial")
    (work / ".megent").mkdir()
    (work / ".megent" / "private").write_text("internal")
    (work / "linked.txt").symlink_to(work / ".megent" / "private")
    ctx.plans.save(task.id, [{"text": "调查", "done": True}, {"text": "复核", "done": False}])
    for i in range(4):
        ctx.calls.record(task.id, lease.generation, f"c{i}", "Read", {}, "ok")
    cfg = tasks.config(task.id)
    assert "快到上限了" in ctx.guard.step_hook(lease, cfg).notes[0]
    assert ctx.guard.step_hook(lease, cfg) is None
    assert sum("快到上限了" in entry.content.get("text", "") for entry in history.path_to_root(task.session_id)) == 1
    ctx.calls.record(task.id, lease.generation, "c4", "Read", {}, "ok")
    with pytest.raises(Parked, match="cap_tool_calls"):
        await ctx.gate.check(lease)
    assert tasks.get(task.id).state is S.PAUSED
    rows = conn.execute("SELECT kind, body FROM outgoing WHERE task_id=? ORDER BY id", (task.id,)).fetchall()
    assert [kind for kind, _ in rows] == ["text"]
    assert "✓ 调查\n○ 复核" in render_text(json.loads(rows[0][1]))
    assert (work / "draft.txt").read_text() == "partial"
    assert await ctx.pause.continue_task(task.id)
    assert tasks.get(task.id).caps == {"cost": 10, "minutes": 60, "tool_calls": 10}


async def test_fast_task_cap_pause_sends_no_scratch_files(conn, tasks, history, home, cap_context):
    """撞上限（极速、普通都一样）：工作目录里多是查资料的草稿，不发出去，只发暂停的说明"""
    ctx = cap_context
    task = tasks.create(history.new_session("pending"), "鲁迅是谁", "client", prompt_version="stage2-1",
                        caps={"cost": 10, "minutes": 60, "tool_calls": 1}, mode="fast")
    tasks.transition(task.id, S.RUNNING, "start")
    lease = tasks.issue_lease(task.id)
    work = home.task_dirs(task.id).work
    for name in ("obama.json", "trips.json", "zh.json"):
        (work / name).write_text("{}")
    ctx.calls.record(task.id, lease.generation, "c0", "Bash", {}, "ok")
    with pytest.raises(Parked, match="cap_tool_calls"):
        await ctx.gate.check(lease)
    assert tasks.get(task.id).state is S.PAUSED
    rows = conn.execute("SELECT kind, body FROM outgoing WHERE task_id=? ORDER BY id", (task.id,)).fetchall()
    assert [kind for kind, _ in rows] == ["text"]
    assert json.loads(rows[0][1])["parts"][0]["text_key"] == "task.system_paused.cap_kept"
    assert not list((home.delivered_root / task.id).glob("cap-*"))


async def test_direct_time_cap_excludes_legacy_tasks(conn, tasks, history, cap_context):
    ctx = cap_context
    legacy = tasks.create(history.new_session("pending"), "旧任务", "client", prompt_version="stage1-1",
                          caps={"cost": 10, "minutes": 1, "tool_calls": 5})
    tasks.transition(legacy.id, S.RUNNING, "start")
    ctx_legacy_lease = tasks.issue_lease(legacy.id)
    for lease in (ctx_legacy_lease, ctx.lease):
        run = tasks.start_run(lease.task_id, lease.generation, "work")
        conn.execute("UPDATE task_runs SET started_at=started_at-600 WHERE id=?", (run,))
    tasks.set_caps(ctx.task.id, {"cost": 10, "minutes": 1, "tool_calls": 5})
    await ctx.gate.check(ctx_legacy_lease)
    with pytest.raises(Parked, match="cap_minutes"):
        await ctx.gate.check(ctx.lease)
    assert tasks.get(ctx.task.id).pause_reason == "cap_minutes"


async def test_direct_count_tokens_parks_on_cap(conn, tasks, history, settings, cap_context):
    ctx = cap_context
    tasks.set_caps(ctx.task.id, {"cost": 10, "minutes": 60, "tool_calls": 1})
    ctx.calls.record(ctx.task.id, ctx.lease.generation, "c0", "Read", {}, "ok")
    gateway = ModelGateway(tasks, history, settings, FakeKeychain(), gate=ctx.gate)
    with pytest.raises(Parked, match="cap_tool_calls"):
        await gateway.count_tokens(ctx.lease, Slot.WORK, [], None)
    assert tasks.get(ctx.task.id).state is S.PAUSED
    assert conn.execute("SELECT kind FROM outgoing WHERE task_id=?", (ctx.task.id,)).fetchall() == [("text",)]


async def test_direct_parallel_tools_share_the_task_cap(tasks, history, cap_context):
    from megent.tools.gateway import ToolGateway
    from tests.fakes import FakeRegistry, FakeSandbox

    ctx = cap_context
    tasks.set_caps(ctx.task.id, {"cost": 10, "minutes": 60, "tool_calls": 1})
    started = asyncio.Event()
    release = asyncio.Event()

    class DelayedTool(FakeTool):
        async def __call__(self, **kwargs):
            started.set()
            await release.wait()
            return await super().__call__(**kwargs)

    tool = DelayedTool()
    gateway = ToolGateway(tasks, history, FakeRegistry(tool), lambda _: FakeSandbox(),
                          calls=ctx.calls, gate=ctx.gate)
    cfg = tasks.config(ctx.task.id)
    first = asyncio.create_task(gateway.invoke(ctx.lease, cfg, "reply", "Read", "c1", {"file_path": "first"}))
    await asyncio.wait_for(started.wait(), 2)
    second_started = asyncio.Event()

    async def second_call():
        second_started.set()
        return await gateway.invoke(ctx.lease, cfg, "reply", "Read", "c2", {"file_path": "second"})

    second = asyncio.create_task(second_call())
    await second_started.wait()
    release.set()
    assert (await first).is_last
    with pytest.raises(Parked, match="cap_tool_calls"):
        await second
    assert tool.calls == [{"file_path": "first"}]
    assert ctx.calls.count(ctx.task.id) == 1
