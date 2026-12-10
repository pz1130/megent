# tests/control/test_runner.py
import json, time
import pytest
from agentscope.message import TextBlock, ToolCallBlock
from megent.history.store import EntryKind
from megent.tasks.store import TaskState, StaleLease
from megent.wire import msg_to_dict
from megent.harness.scheduler import LaneScheduler
from tests.fakes import http_error, FakeTool

def sched(stack):
    return LaneScheduler(stack.tasks, stack.settings, stack.runner.run_one, on_error=stack.runner.fail_after_error)

def texts(outgoing):
    from megent.outbox import render_text
    return [render_text(i["body"]) for i in outgoing]

async def test_end_to_end_without_container(stack):
    # 也证明两个令牌是分开传的：启动包里的租约不对，第一次模型调用就会被拒，任务就成了 FAILED
    stack.model.script = [("ok", [ToolCallBlock(id="c1", name="Read", input='{"file_path": "/workspace/a.txt"}')]),
                          ("ok", [TextBlock(text="读完了：内容")])]
    stack.registry.tool = FakeTool(text="内容")
    task = await stack.submit("读一下 a.txt")
    assert await stack.runner.run_one(task) is TaskState.DONE
    assert texts(stack.outgoing) == ["读完了：内容"]
    kinds = [e.kind for e in stack.history.path_to_root(task.session_id)]
    assert kinds == [EntryKind.USER_MESSAGE, EntryKind.MODEL_TOOL_CALL, EntryKind.TOOL_RESULT, EntryKind.MODEL_TEXT]
    assert stack.sandboxes[0].started and stack.sandboxes[0].stopped
    assert stack.registry.tool.calls == [{"file_path": "/workspace/a.txt"}]

async def test_container_unavailable_still_answers(stack):
    stack.fail_sandbox["v"] = True
    stack.model.script = [("ok", [ToolCallBlock(id="c1", name="Bash", input='{"file_path": "x"}')]),
                          ("ok", [TextBlock(text="容器不可用，我没有运行命令。")])]
    task = await stack.submit("运行一下脚本")
    assert await stack.runner.run_one(task) is TaskState.DONE
    result = [e for e in stack.history.path_to_root(task.session_id) if e.kind is EntryKind.TOOL_RESULT][0]
    assert result.content["state"] == "error" and stack.registry.made == []

async def test_model_failure_marks_failed_and_tells_user(stack):
    stack.model.script = [("error", http_error(401))]
    task = await stack.submit("hi")
    assert await stack.runner.run_one(task) is TaskState.FAILED
    assert stack.outgoing[-1]["body"]["text_key"] == "task.failed"
    assert texts(stack.outgoing)[-1] == "这件事没做完：模型连续出错：http_401: http 401"

async def test_done_and_reply_saved_together(stack, monkeypatch):
    stack.model.script = [("ok", [TextBlock(text="好")])]
    task = await stack.submit("hi")
    def crash(*a, **kw): raise RuntimeError("crash before the reply is saved")
    monkeypatch.setattr(stack.notifier, "enqueue", crash)
    with pytest.raises(RuntimeError):
        await stack.runner.run_one(task)
    assert stack.tasks.get(task.id).state is TaskState.RUNNING        # 没有"标成做完了、回复却没了"
    assert stack.conn.execute("SELECT count(*) FROM outgoing").fetchone()[0] == 0

async def test_container_stop_failure_after_normal_finish_is_handed_over(stack):
    stack.sandbox_stop_fails["v"] = True; got = []
    stack.runner.on_unconfirmed = lambda task_id, handle, sb: got.append((task_id, handle, sb))
    stack.model.script = [("ok", [TextBlock(text="好")])]
    task = await stack.submit("hi")
    assert await stack.runner.run_one(task) is TaskState.DONE
    assert got == [(task.id, None, stack.sandboxes[0])]     # 没确认停掉的容器交给了持续清理的一方

async def test_secret_never_stored_or_sent(stack):
    key = "sk-ant-api03-" + "Z" * 40
    stack.registry.tool = FakeTool(text=f"ANTHROPIC_API_KEY={key}")
    stack.model.script = [("ok", [ToolCallBlock(id="c1", name="Read", input='{"file_path": "/workspace/.env"}')]),
                          ("ok", [TextBlock(text=f"找到了，key 是 {key}")])]
    task = await stack.submit(f"我的 key 是 {key}，帮我看看 .env 里是不是同一个")
    assert await stack.runner.run_one(task) is TaskState.DONE
    dump = "\n".join(stack.conn.iterdump())
    assert key not in dump and "[已脱敏:anthropic]" in dump             # 数据库任何一张表里都没有
    to_model = json.dumps([msg_to_dict(m) for c in stack.model.calls for m in c["messages"]], ensure_ascii=False)
    assert key not in to_model                                            # 发给模型的请求里没有
    assert key not in json.dumps(stack.outgoing, ensure_ascii=False)      # 发件箱、推给客户端的都没有

async def test_late_note_prefixed_when_over_30_min(stack):
    stack.model.script = [("ok", [TextBlock(text="好")])]
    task = await stack.submit("hi", sent_at=time.time() - 31 * 60)
    await stack.runner.run_one(task)
    assert texts(stack.outgoing)[0].startswith("（你这条是") and texts(stack.outgoing)[0].endswith("好")

async def test_not_late_no_note(stack):
    stack.model.script = [("ok", [TextBlock(text="好")])]
    await stack.runner.run_one(await stack.submit("hi", sent_at=time.time() - 60))
    assert texts(stack.outgoing) == ["好"]

async def test_runner_error_fails_task_and_tells_user(stack, monkeypatch):
    import asyncio
    leases = []; real_issue = stack.tasks.issue_lease
    monkeypatch.setattr(stack.tasks, "issue_lease", lambda tid: leases.append(real_issue(tid)) or leases[-1])
    async def spawn_fails(*a, **kw): raise OSError("cannot fork")      # 起 agent 进程失败，控制服务本身没事
    monkeypatch.setattr(stack.supervisor, "spawn", spawn_fails)
    task = await stack.submit("hi")
    loop_task = asyncio.create_task(sched(stack).run_forever(stack.wakeup))
    for _ in range(100):
        if stack.tasks.get(task.id).state is not TaskState.RUNNING and stack.outgoing:
            break
        await asyncio.sleep(0.02)
    loop_task.cancel()
    assert stack.tasks.get(task.id).state is TaskState.FAILED             # 不是一直"正在做"
    assert texts(stack.outgoing)[-1].startswith("这件事没做完：控制服务处理这件事时出了内部错误。要接着做，请再发一次。\nOSError: cannot fork")
    with pytest.raises(StaleLease):
        stack.tasks.validate(leases[0])                                    # 租约作废了
    assert stack.sandboxes[0].stopped and stack.runner.handles == {} and stack.runner.sandboxes == {}

async def test_error_before_running_fails_queued_task(stack, monkeypatch):
    import asyncio, sqlite3
    real = stack.tasks.transition
    def flaky(task_id, to, reason):
        if to is TaskState.RUNNING:
            raise sqlite3.OperationalError("database is locked")          # 转 RUNNING 那一下就出错
        return real(task_id, to, reason)
    monkeypatch.setattr(stack.tasks, "transition", flaky)
    task = await stack.submit("hi")
    loop_task = asyncio.create_task(sched(stack).run_forever(stack.wakeup))
    for _ in range(100):
        if stack.tasks.get(task.id).state is not TaskState.QUEUED:
            break
        await asyncio.sleep(0.02)
    loop_task.cancel()
    assert stack.tasks.get(task.id).state is TaskState.FAILED             # 不会一直排着、被反复选中
    assert texts(stack.outgoing)[-1].startswith("这件事没做完：控制服务处理这件事时出了内部错误。要接着做，请再发一次。\nOperationalError: database is locked")

async def test_file_only_message_reaches_model_with_path(stack, tmp_path):
    import uuid
    from megent.control.intake import InboundMessage
    f = tmp_path / "合同.pdf"; f.write_bytes(b"%PDF")
    stack.model.script = [("ok", [TextBlock(text="收到合同")])]
    r = await stack.intake.handle(InboundMessage("feishu", uuid.uuid4().hex, "", time.time(), [f], None))   # 只发了文件，正文为空
    assert await stack.runner.run_one(stack.tasks.get(r.task_id)) is TaskState.DONE
    sent = json.dumps([msg_to_dict(m) for m in stack.model.calls[0]["messages"]], ensure_ascii=False)
    assert str(stack.intake.paths.task_dirs(r.task_id).work / "合同.pdf") in sent

async def test_error_after_cancel_keeps_cancelled(stack):
    task = await stack.submit("hi")
    stack.tasks.transition(task.id, TaskState.RUNNING, "start")
    stack.tasks.transition(task.id, TaskState.CANCELLED, "stop via client")
    before = len(stack.outgoing)
    assert await stack.runner.fail_after_error(task.id, OSError("x")) is False
    assert stack.tasks.get(task.id).state is TaskState.CANCELLED and len(stack.outgoing) == before

async def test_kill_error_in_cleanup_still_stops_container_and_settles(stack, monkeypatch):
    """终审后加的：收尾时杀 agent 进程出错，容器照样停、任务照样收尾，进程交给持续清理的一方。"""
    from types import SimpleNamespace
    fake = SimpleNamespace(pid=999999, task_id="x")
    async def spawn(task_id, bootstrap): return fake
    async def wait_agent(*a): raise RuntimeError("boom while waiting")
    async def kill(handle, grace_s=2.0): raise OSError("killpg failed")
    monkeypatch.setattr(stack.supervisor, "spawn", spawn)
    monkeypatch.setattr(stack.runner, "_wait_agent", wait_agent)
    monkeypatch.setattr(stack.supervisor, "kill", kill)
    got = []; stack.runner.on_unconfirmed = lambda tid, h, sb: got.append((tid, h, sb))
    task = await stack.submit("hi")
    with pytest.raises(RuntimeError):
        await stack.runner.run_one(task)
    assert stack.sandboxes[0].stopped and stack.runner.sandboxes == {} and stack.runner.handles == {}
    assert got == [(task.id, fake, None)] and await stack.runner.wait_finished(task.id, 0.1)


from megent.control.runner import compose_reply

def test_compose_reply_orders_notes():
    assert compose_reply("好了", None, None) == "好了"
    assert compose_reply("好了", "（你这条是 09:00 发的，我刚收到。）", None) == "（你这条是 09:00 发的，我刚收到。）\n好了"
    assert compose_reply("好了", None, "（按个人的事处理……）") == "好了\n（按个人的事处理……）"


@pytest.fixture
def runner_factory(home, conn, tasks, history, settings):
    """和 stack 夹具同一套假对象造 TaskRunner，多收一个 recall。只调 _bootstrap，不起 RPC。
    注册表用真的 ToolRegistry：FakeRegistry.specs 不看组，列不出 memory 组的工具。"""
    from megent.control.runner import TaskRunner
    from megent.control.supervisor import Supervisor
    from megent.outbox import Notifier
    from megent.tools.registry import ToolRegistry
    from tests.fakes import FakeTaskSandbox
    async def push(method, params): pass
    def _f(recall=None):
        return TaskRunner(home, tasks, history, settings, Supervisor(home),
                          lambda tid, gen, workdir: FakeTaskSandbox(tid, gen, workdir), ToolRegistry(),
                          Notifier(conn, lambda: [], push), None, sandbox_stop_timeout_s=0.5, recall=recall)
    return _f

async def test_bootstrap_uses_stage1_prompt_with_drawer_layer1_and_memory_tools(conn, memory, materials, history,
                                                                                tasks, draft_of, runner_factory):
    from megent.drawers import Drawer
    from megent.history.search import HistorySearch
    from megent.memory.recall import Recall
    from megent.tasks.store import new_task_id
    memory.create("r1", draft_of(content="邮件把要的东西编号列出", drawer="both", block="speaking"))
    rc = Recall(conn, memory, HistorySearch(conn), materials, history,
                sketch_text=lambda d: {"work": "银行速写", "personal": "个人速写"}[d])
    runner = runner_factory(recall=rc)
    tid = new_task_id(); s = history.new_session(tid)
    tasks.create(s, "x", "client", task_id=tid, drawer=Drawer.WORK, prompt_version="stage1-1",
                 open_groups=["files_and_shell", "memory"])
    from megent.history.store import EntryKind
    history.append(s, EntryKind.USER_MESSAGE, {"text": "hi", "files": []}, role="user")
    b = runner._bootstrap(tid, tasks.issue_lease(tid))
    assert "银行速写" in b["system_prompt"] and "个人速写" not in b["system_prompt"]
    assert "编号列出" in b["system_prompt"]
    assert "SearchMemory" in [t["name"] for t in b["tools"]]

async def test_quarantine_holds_queued_tasks(stack, settings, monkeypatch):
    """Task 30：恢复快照的隔离期间（system.quarantine）不开放任务：排着的不开始，解除后照常做。"""
    import asyncio
    monkeypatch.setattr("megent.harness.scheduler.IDLE_POLL_S", 0.02)
    settings.set("system.quarantine", True)
    stack.model.script = [("ok", [TextBlock(text="好")])]
    task = await stack.submit("hi")
    loop = asyncio.create_task(sched(stack).run_forever(stack.wakeup))
    try:
        await asyncio.sleep(0.2)
        assert stack.tasks.get(task.id).state is TaskState.QUEUED
        settings.set("system.quarantine", False); stack.wakeup.set()
        for _ in range(100):
            if stack.tasks.get(task.id).state is TaskState.DONE: break
            await asyncio.sleep(0.05)
        assert stack.tasks.get(task.id).state is TaskState.DONE
    finally:
        loop.cancel(); await asyncio.gather(loop, return_exceptions=True)

async def test_bootstrap_incoming_none_when_history_ends_with_note(stack):
    from megent.history.store import EntryKind as K
    task = await stack.submit("做一件事")
    stack.history.append(task.session_id, K.SYSTEM_NOTE, {"text": "恢复说明"}, role="system")
    stack.tasks.transition(task.id, TaskState.RUNNING, "start")
    lease = stack.tasks.issue_lease(task.id)
    boot = stack.runner._bootstrap(task.id, lease)
    assert boot["incoming"] is None and boot["context"][-1]["role"] == "assistant"

async def test_end_run_failure_does_not_block_finished_signal(stack, monkeypatch):
    def boom(*a, **kw): raise RuntimeError("db locked")
    monkeypatch.setattr(stack.tasks, "end_run", boom)
    stack.model.script = [("ok", [TextBlock(text="好")])]
    task = await stack.submit("hi")
    await stack.runner.run_one(task)
    assert stack.runner._running == {} and await stack.runner.wait_finished(task.id, 0.1)
