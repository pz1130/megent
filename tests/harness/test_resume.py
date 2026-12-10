import pytest
from agentscope.message import TextBlock
from megent.harness.resume import Resumer
from megent.history.store import EntryKind as K
from megent.tasks.store import StaleLease, TaskState as S

async def test_restart_continues_with_note_and_priority(stack):
    a = await stack.submit("做到一半")
    stack.tasks.transition(a.id, S.RUNNING, "start")
    lease = stack.tasks.issue_lease(a.id)
    b = await stack.submit("还没开始")
    r = Resumer(stack.conn, stack.tasks, stack.history, current_step=lambda tid: "第 2 步：整理表格")
    assert await r.continue_interrupted("控制服务重启") == [a.id]
    ta = stack.tasks.get(a.id)
    assert ta.state is S.QUEUED and ta.resume_priority == 1
    assert stack.tasks.get(b.id).state is S.QUEUED
    with pytest.raises(StaleLease):
        stack.tasks.validate(lease)
    note = [e for e in stack.history.path_to_root(a.session_id) if e.kind is K.SYSTEM_NOTE][-1]
    assert "控制服务重启" in note.content["text"] and "第 2 步：整理表格" in note.content["text"]

async def test_verify_lines_go_into_note(stack):
    a = await stack.submit("存草稿")
    stack.tasks.transition(a.id, S.RUNNING, "start")
    async def verify(tid):
        assert stack.tasks.get(tid).state is S.VERIFYING
        return ["草稿 <x@megent> 已经在草稿箱里"]
    await Resumer(stack.conn, stack.tasks, stack.history, verify=verify).continue_interrupted("控制服务重启")
    note = [e for e in stack.history.path_to_root(a.session_id) if e.kind is K.SYSTEM_NOTE][-1]
    assert "草稿 <x@megent> 已经在草稿箱里" in note.content["text"]
    assert stack.tasks.get(a.id).state is S.QUEUED

async def test_crash_downtime_not_counted_in_run_time(stack, monkeypatch):
    """跑了 5 分钟崩溃、隔天才启动：运行时间还是 5 分钟，不会一启动就撞时间上限；新运行另算。"""
    import time
    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    a = await stack.submit("做到一半")
    stack.tasks.transition(a.id, S.RUNNING, "start")
    run = stack.tasks.start_run(a.id, 1, "work")
    now[0] = 1300.0
    stack.tasks.touch_run(run)                                        # 最后一次心跳
    now[0] = 1300.0 + 86400                                           # 隔天
    await Resumer(stack.conn, stack.tasks, stack.history).continue_interrupted("控制服务重启")
    assert stack.tasks.run_seconds(a.id) == pytest.approx(300.0)
    assert stack.conn.execute("SELECT ended_at, end_reason FROM task_runs WHERE id=?", (run,)).fetchone() == (1300.0, "crashed")
    stack.tasks.start_run(a.id, 2, "work")
    now[0] += 60
    assert stack.tasks.run_seconds(a.id) == pytest.approx(360.0)

async def test_paused_and_waiting_untouched(stack):
    a = await stack.submit("a"); stack.tasks.pause(a.id, "user", "user")
    b = await stack.submit("b"); stack.tasks.transition(b.id, S.RUNNING, "s"); stack.tasks.park(b.id, S.WAITING_ANSWER, "q")
    assert await Resumer(stack.conn, stack.tasks, stack.history).continue_interrupted("控制服务重启") == []
    assert stack.tasks.get(a.id).state is S.PAUSED and stack.tasks.get(b.id).state is S.WAITING_ANSWER

async def test_continued_task_runs_again_from_history(stack):
    stack.registry.tool = __import__("tests.fakes", fromlist=["FakeTool"]).FakeTool(text="内容")
    a = await stack.submit("读 a.txt 然后告诉我")
    # 第一次运行：模型调了工具，工具结果还没回来就"重启"了——直接在历史里摆出这个样子
    stack.history.append(a.session_id, K.MODEL_TOOL_CALL, {"name": "Read", "input": '{"file_path": "a"}'},
                         role="assistant", as_msg_id="r0", as_block_id="c0")
    stack.tasks.transition(a.id, S.RUNNING, "start")
    await Resumer(stack.conn, stack.tasks, stack.history).continue_interrupted("控制服务重启")
    stack.model.script = [("ok", [TextBlock(text="读完了")])]
    assert await stack.runner.run_one(stack.tasks.get(a.id)) is S.DONE
    sent = stack.model.calls[0]["messages"]
    flat = str([m.content for m in sent])
    assert "控制服务重启" in flat and "这一步没有执行完" in flat     # 恢复说明和补上的悬空结果都在

async def test_parked_exit_releases_without_message(stack, monkeypatch):
    task = await stack.submit("问我一个问题")
    async def fake_wait(task_id, lease, handle):
        stack.tasks.park(task_id, S.WAITING_ANSWER, "parked_question")
        return 6
    monkeypatch.setattr(stack.runner, "_wait_agent", fake_wait)
    assert await stack.runner.run_one(task) is S.WAITING_ANSWER
    assert stack.outgoing == []
    assert stack.conn.execute("SELECT end_reason FROM task_runs WHERE task_id=?", (task.id,)).fetchone()[0] == "parked_question"

async def test_shutdown_while_running_records_restart(stack, monkeypatch):
    import asyncio
    from megent.harness.scheduler import LaneScheduler
    task = await stack.submit("做很久")
    started = asyncio.Event()
    async def hang(task_id, lease, handle):
        started.set(); await asyncio.Event().wait()
    monkeypatch.setattr(stack.runner, "_wait_agent", hang)
    sched = LaneScheduler(stack.tasks, stack.settings, stack.runner.run_one, on_error=stack.runner.fail_after_error)
    loop_task = asyncio.create_task(sched.run_forever(asyncio.Event()))
    await asyncio.wait_for(started.wait(), 5)
    loop_task.cancel()
    await asyncio.gather(loop_task, return_exceptions=True)
    assert await Resumer(stack.conn, stack.tasks, stack.history).continue_interrupted("控制服务关闭") == [task.id]
    assert stack.tasks.get(task.id).state is S.QUEUED
    assert [e for e in stack.history.path_to_root(task.session_id) if e.kind is K.SYSTEM_NOTE]
    assert stack.outgoing == []
    rows = stack.conn.execute("SELECT ended_at, end_reason FROM task_runs WHERE task_id=?", (task.id,)).fetchall()
    assert len(rows) == 1 and rows[0][0] is not None and rows[0][1] == "restart"


async def test_restart_drops_running_tool_calls(stack):
    from megent.harness.calls import ToolCallLog
    a = await stack.submit("做到一半")
    stack.tasks.transition(a.id, S.RUNNING, "start")
    calls = ToolCallLog(stack.conn)
    done = calls.record(a.id, 1, "c0", "Bash", {}, "ok")
    calls.reserve(a.id, 1, "c1", "Plan", {})                          # 崩溃时还在执行
    await Resumer(stack.conn, stack.tasks, stack.history).continue_interrupted("控制服务重启")
    assert [r[0] for r in stack.conn.execute("SELECT id FROM tool_calls")] == [done]
