# tests/harness/test_plan_progress.py
import pytest
from megent.harness.plan import PlanStore
from megent.harness.progress import ProgressReporter
from megent.outbox import Notifier, render_text

@pytest.fixture
def env(conn, tasks, history):
    sent = []
    async def push(m, p):
        if m == "chat.appended": sent.append(p["item"])
    n = Notifier(conn, lambda: [], push)
    plans = PlanStore(conn)
    rep = ProgressReporter(conn, tasks, plans, n)
    t = tasks.create(history.new_session("pending"), "审计邮件", "client")
    return plans, rep, t, sent, conn

def steps(n, done):
    return [{"text": f"第{i + 1}件", "done": i < done} for i in range(n)]

def purposes(conn, task_id):
    return [r[0] for r in conn.execute("SELECT purpose FROM outgoing WHERE task_id=? ORDER BY id", (task_id,))]

async def test_eight_steps_reports_at_2_4_6_not_8(env):
    plans, rep, t, sent, conn = env
    marks = []
    for done in range(0, 9):
        plans.save(t.id, steps(8, done))
        oids = await rep.after_plan(t.id)
        if oids:
            marks.append(done)
    assert marks == [2, 4, 6]
    assert purposes(conn, t.id) == ["progress"] * 3
    last = conn.execute("SELECT body FROM outgoing WHERE task_id=? ORDER BY id DESC", (t.id,)).fetchone()[0]
    assert "进度 75%" in render_text(__import__("json").loads(last))

async def test_plan_grows_no_repeat_reports(env):
    plans, rep, t, sent, conn = env
    for done in (2, 4):
        plans.save(t.id, steps(8, done)); await rep.after_plan(t.id)       # 25、50
    plans.save(t.id, steps(12, 4)); assert await rep.after_plan(t.id) == []   # 33%：不重报
    plans.save(t.id, steps(12, 6)); assert await rep.after_plan(t.id) == []   # 50%：报过了
    plans.save(t.id, steps(12, 9)); oids = await rep.after_plan(t.id)         # 75%
    assert len(oids) == 1
    body = conn.execute("SELECT body FROM outgoing WHERE id=?", (oids[0],)).fetchone()[0]
    text = render_text(__import__("json").loads(body))
    assert "进度 75%" in text and "计划改过，现在共 12 步" in text

async def test_three_step_task_only_delivery(env):
    plans, rep, t, sent, conn = env
    for done in range(4):
        plans.save(t.id, steps(3, done)); assert await rep.after_plan(t.id) == []

async def test_one_step_crossing_two_marks_reports_the_higher(env):
    plans, rep, t, sent, conn = env
    plans.save(t.id, steps(6, 3))
    oids = await rep.after_plan(t.id)
    assert len(oids) == 1
    assert conn.execute("SELECT mark FROM progress_marks WHERE task_id=? ORDER BY mark", (t.id,)).fetchall() == [(25,), (50,)]

async def test_long_plan_message_once(env):
    plans, rep, t, sent, conn = env
    plans.save(t.id, steps(16, 0)); await rep.after_plan(t.id)
    plans.save(t.id, steps(17, 0)); await rep.after_plan(t.id)
    assert purposes(conn, t.id) == ["plan"]
    assert plans.current_step(t.id) == "第 1 步：第1件"

def test_parts_render():
    assert render_text({"parts": [{"text": "a"}, {"text_key": "progress.replanned", "params": {"n": 3}}]}) == \
        "a\n计划改过，现在共 3 步。"


# ---- 修正第 1 轮补的测试 ----

async def test_all_done_registers_marks_without_report(env):
    plans, rep, t, sent, conn = env
    plans.save(t.id, steps(8, 5))
    assert len(await rep.after_plan(t.id)) == 1                              # 62%：报 50%
    plans.save(t.id, steps(8, 8))
    assert await rep.after_plan(t.id) == []                                  # 100% 就是交付，不报 75%
    assert conn.execute("SELECT mark, outgoing_id FROM progress_marks WHERE task_id=? AND mark=75",
                        (t.id,)).fetchone() == (75, None)
    assert purposes(conn, t.id) == ["progress"]


async def test_stale_plan_call_leaves_plan_untouched(conn, tasks, history):
    from megent.harness.calls import ToolCallLog
    from megent.harness.plan import PlanTool
    from megent.tasks.store import StaleLease, TaskState as S
    from megent.tools.gateway import ToolGateway
    from megent.tools.registry import ToolRegistry
    from megent.tools.service_tools import ServiceTools
    n = Notifier(conn, lambda: [], lambda m, p: __import__("asyncio").sleep(0))
    plans = PlanStore(conn)
    tool = PlanTool(plans, ProgressReporter(conn, tasks, plans, n))
    async def stale_plan(lease, cfg, args, record_id):
        out = await tool(lease, cfg, args, record_id)
        tasks.invalidate(lease.task_id)                                       # 执行期间被"停"了
        return out
    svc = ServiceTools(recall=None)
    svc.register("Plan", stale_plan)
    gw = ToolGateway(tasks, history, ToolRegistry(), lambda tid: None, service=svc, calls=ToolCallLog(conn))
    t = tasks.create(history.new_session("pending"), "x", "client", open_groups=["plan"])
    tasks.transition(t.id, S.RUNNING, "s")
    plans.save(t.id, steps(4, 1))
    lease = tasks.issue_lease(t.id)
    with pytest.raises(StaleLease):
        await gw.invoke(lease, tasks.config(t.id), "r1", "Plan", "c1", {"steps": steps(5, 3)})
    p = plans.get(t.id)
    assert p.version == 1 and p.total == 4 and p.done == 1


async def test_plan_tool_saves_in_commit(conn, tasks, history):
    from megent.harness.calls import ToolCallLog
    from megent.harness.plan import PlanTool
    from megent.tasks.store import TaskState as S
    from megent.tools.gateway import ToolGateway
    from megent.tools.registry import ToolRegistry
    from megent.tools.service_tools import ServiceTools
    n = Notifier(conn, lambda: [], lambda m, p: __import__("asyncio").sleep(0))
    plans = PlanStore(conn)
    svc = ServiceTools(recall=None)
    svc.register("Plan", PlanTool(plans, ProgressReporter(conn, tasks, plans, n)))
    gw = ToolGateway(tasks, history, ToolRegistry(), lambda tid: None, service=svc, calls=ToolCallLog(conn))
    t = tasks.create(history.new_session("pending"), "x", "client", open_groups=["plan"])
    tasks.transition(t.id, S.RUNNING, "s")
    lease = tasks.issue_lease(t.id)
    chunk = await gw.invoke(lease, tasks.config(t.id), "r1", "Plan", "c1", {"steps": steps(8, 2)})
    assert "计划已记下（第 1 版，共 8 步，已完成 2 步）" in chunk.content[0].text
    assert plans.get(t.id).version == 1
    assert purposes(conn, t.id) == ["progress"]                               # after 读到已存的计划
