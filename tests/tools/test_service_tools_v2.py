# tests/tools/test_service_tools_v2.py
import asyncio
import pytest
from agentscope.message import ToolResultState
from megent.harness.calls import ToolCallLog
from megent.tools.registry import TOOL_GROUPS, ToolRegistry
from megent.tools.service_tools import SERVICE_SPECS, ServiceTools, ToolOutcome
from megent.tools.gateway import ToolGateway
from megent.tasks.store import TaskState as S

def test_all_stage2_tools_have_specs_and_groups():
    names = {s.name for s in SERVICE_SPECS}
    for n in ("Plan", "Ask", "Deliver", "Note", "InstallPackages", "JobStatus", "JobWait", "JobStop",
              "MailSearch", "MailRead", "MailSaveAttachment", "MailSaveDraft", "MailArchive", "MailMove"):
        assert n in names
    assert TOOL_GROUPS["plan"] == ["Plan"] and TOOL_GROUPS["deliver"] == ["Deliver"]
    assert set(TOOL_GROUPS["mail"]) == {"MailSearch", "MailRead", "MailSaveAttachment", "MailSaveDraft",
                                        "MailArchive", "MailMove"}
    specs = ToolRegistry().specs(["plan", "deliver"])
    assert [s.name for s in specs] == ["Plan", "Deliver"]

async def test_commit_runs_in_same_transaction_and_after_after_commit(conn, tasks, history):
    seen = []
    svc = ServiceTools(recall=None)
    async def handler(lease, cfg, args, record_id):
        def commit():
            assert conn.in_transaction
            seen.append(("commit", record_id))
            return []
        async def after():
            assert not conn.in_transaction
            seen.append(("after", record_id))
        return ToolOutcome("计划已记下", commit=commit, after=after)
    svc.register("Plan", handler)
    gw = ToolGateway(tasks, history, ToolRegistry(), lambda tid: None, service=svc, calls=ToolCallLog(conn))
    t = tasks.create(history.new_session("pending"), "x", "client", open_groups=["plan"])
    tasks.transition(t.id, S.RUNNING, "s")
    lease = tasks.issue_lease(t.id)
    chunk = await gw.invoke(lease, tasks.config(t.id), "r1", "Plan", "c1", {"steps": [{"text": "a", "done": False}]})
    rid = ToolCallLog(conn).recent(t.id, 1)[0].id
    assert seen == [("commit", rid), ("after", rid)]
    assert chunk.content[0].text == f"#{rid} 计划已记下"

async def test_handler_runs_outside_any_transaction_and_stale_call_leaves_no_row(conn, tasks, history):
    from megent.tasks.store import StaleLease
    seen = []
    svc = ServiceTools(recall=None)
    async def handler(lease, cfg, args, record_id):
        seen.append((conn.in_transaction, ToolCallLog(conn).get(record_id).outcome))
        await asyncio.sleep(0)
        tasks.invalidate(lease.task_id)                     # 执行期间被"停"了
        return ToolOutcome("x", commit=lambda: seen.append("commit") or [])
    svc.register("Plan", handler)
    gw = ToolGateway(tasks, history, ToolRegistry(), lambda tid: None, service=svc, calls=ToolCallLog(conn))
    t = tasks.create(history.new_session("pending"), "x", "client", open_groups=["plan"])
    tasks.transition(t.id, S.RUNNING, "s")
    lease = tasks.issue_lease(t.id)
    with pytest.raises(StaleLease):                       # 参数要合法（Plan 至少一步），否则在 handler 之前就被 bad_args 拦下（第 22 轮审阅）
        await gw.invoke(lease, tasks.config(t.id), "r1", "Plan", "c1", {"steps": [{"text": "a", "done": False}]})
    assert seen == [(False, "running")]                       # 编号已提交；执行时没有开着的事务；commit 没调
    assert conn.execute("SELECT count(*) FROM tool_calls").fetchone()[0] == 0

async def test_unregistered_service_tool_says_not_available(conn, tasks, history):
    gw = ToolGateway(tasks, history, ToolRegistry(), lambda tid: None, service=ServiceTools(recall=None),
                     calls=ToolCallLog(conn))
    t = tasks.create(history.new_session("pending"), "x", "client", open_groups=["mail"])
    tasks.transition(t.id, S.RUNNING, "s")
    lease = tasks.issue_lease(t.id)
    chunk = await gw.invoke(lease, tasks.config(t.id), "r1", "MailSearch", "c1", {"queries": ["a"]})
    assert chunk.state == ToolResultState.ERROR and "还不可用" in chunk.content[0].text


# ---- 以下是实现者补的测试（reserve / finish / discard、取消、announce、老提示版本）----

def test_reserve_finish_discard_and_running_rows_ignored(conn, tasks, history):
    log = ToolCallLog(conn)
    t = tasks.create(history.new_session("pending"), "x", "client")
    rid = log.reserve(t.id, 1, "c1", "Bash", {"command": "ls"})
    assert not conn.in_transaction                                  # 自己的小事务，已提交
    rec = log.get(rid)
    assert rec.outcome == "running" and rec.ended_at == rec.started_at
    assert log.count(t.id) == 0 and log.recent(t.id, 5) == [] and not log.called(t.id, ["Bash"])
    log.finish(rid, "ok", exit_code=0, files_changed=["a.txt"], produced=True, entry_id=7, plan_done=2)
    rec = log.get(rid)
    assert (rec.outcome, rec.exit_code, rec.files_changed, rec.produced, rec.entry_id) == ("ok", 0, ["a.txt"], True, 7)
    assert conn.execute("SELECT plan_done FROM tool_calls WHERE id=?", (rid,)).fetchone()[0] == 2
    assert log.count(t.id) == 1 and [r.id for r in log.recent(t.id, 5)] == [rid] and log.called(t.id, ["Bash"])
    rid2 = log.reserve(t.id, 1, "c2", "Bash", {"command": "x"})
    conn.execute("INSERT INTO bg_jobs(id, task_id, generation, tool_call_id, status, output_path, started_at) "
                 "VALUES ('j1', ?, 1, ?, 'running', 'x', 'now')", (t.id, rid2))
    log.discard(rid2)                                               # 指向它的后台作业留着，tool_call_id 置空
    assert log.get(rid2) is None
    assert conn.execute("SELECT tool_call_id FROM bg_jobs WHERE task_id=?", (t.id,)).fetchone()[0] is None


async def test_cancelled_handler_leaves_no_row(conn, tasks, history):
    svc = ServiceTools(recall=None)
    started = asyncio.Event()
    async def handler(lease, cfg, args, record_id):
        started.set()
        await asyncio.sleep(3600)
    svc.register("Plan", handler)
    gw = ToolGateway(tasks, history, ToolRegistry(), lambda tid: None, service=svc, calls=ToolCallLog(conn))
    t = tasks.create(history.new_session("pending"), "x", "client", open_groups=["plan"])
    tasks.transition(t.id, S.RUNNING, "s")
    lease = tasks.issue_lease(t.id)
    job = asyncio.create_task(gw.invoke(lease, tasks.config(t.id), "r1", "Plan", "c1",
                                        {"steps": [{"text": "a", "done": False}]}))
    await started.wait()
    assert conn.execute("SELECT outcome FROM tool_calls").fetchall() == [("running",)]
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert conn.execute("SELECT count(*) FROM tool_calls").fetchone()[0] == 0


async def test_commit_outgoing_announced_after_commit(conn, tasks, history):
    from megent.outbox import Notifier, OutgoingKind
    pushed = []
    async def push(m, p):
        assert not conn.in_transaction
        pushed.append(p["item"]["id"])
    notifier = Notifier(conn, lambda: [], push)
    svc = ServiceTools(recall=None)
    t = tasks.create(history.new_session("pending"), "x", "client", open_groups=["plan"])
    async def handler(lease, cfg, args, record_id):
        return ToolOutcome("好", commit=lambda: [notifier.enqueue(t.id, OutgoingKind.TEXT, {"text": "计划"},
                                                                 purpose="plan")])
    svc.register("Plan", handler)
    gw = ToolGateway(tasks, history, ToolRegistry(), lambda tid: None, service=svc, calls=ToolCallLog(conn),
                     notifier=notifier)
    tasks.transition(t.id, S.RUNNING, "s")
    lease = tasks.issue_lease(t.id)
    await gw.invoke(lease, tasks.config(t.id), "r1", "Plan", "c1", {"steps": [{"text": "a", "done": False}]})
    oid = conn.execute("SELECT id FROM outgoing WHERE purpose='plan'").fetchone()[0]
    assert pushed == [oid]


async def test_stage1_tools_registered_and_remember_unavailable_without_tool():
    svc = ServiceTools(recall=None)
    assert {"SearchMemory", "Plan", "MailMove"} <= svc.names()
    out = await svc.invoke(None, None, "Remember", {}, 1)
    assert out.state == ToolResultState.ERROR and "还不可用" in out.text


def test_is_harness2():
    from megent.harness.turns import is_harness2
    assert not is_harness2("stage0-1") and not is_harness2("stage1-1") and is_harness2("stage2-1")
