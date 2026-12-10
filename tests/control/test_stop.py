# tests/control/test_stop.py
import asyncio, os, time
from agentscope.message import ToolCallBlock
from megent.control.stop import StopController
from megent.cards import CardService
from megent.tasks.store import TaskState
from tests.fakes import FakeTool

def alive(pid):
    try:
        os.kill(pid, 0); return True
    except ProcessLookupError:
        return False

def make_stop(stack, conn, **kw):
    """和 ControlService 一样接好 runner.on_unconfirmed = stop.adopt（第十八轮审阅：原来只有一个测试手工接了）。"""
    cards = CardService(conn, stack.notifier, lambda *a: asyncio.sleep(0))
    stop = StopController(stack.tasks, stack.runner, stack.supervisor, cards, stack.notifier, model_gw=stack.model_gw, **kw)
    stack.runner.on_unconfirmed = stop.adopt
    return stop

def keys(stack):
    """"停"说的话按写进库的顺序读（推送现在在后台发、不等它，不能拿推送来数）。"""
    import json
    rows = stack.conn.execute("SELECT body FROM outgoing WHERE task_id IS NULL ORDER BY id").fetchall()
    return [json.loads(r[0]).get("text_key") for r in rows]

async def start_long_task(stack, script):
    stack.model.script = script
    task = await stack.submit("做一件很久的事")
    run = asyncio.create_task(stack.runner.run_one(task))
    for _ in range(100):
        if task.id in stack.runner.handles and stack.model.calls:
            break
        await asyncio.sleep(0.05)
    return task, run

async def test_stop_kills_agent_and_container_within_5s(stack, conn):
    stop = make_stop(stack, conn)
    task, run = await start_long_task(stack, [("hang", 30)])
    pid = stack.runner.handles[task.id].pid
    t0 = time.monotonic(); rep = await stop.stop_all("feishu")
    assert time.monotonic() - t0 < 5 and rep.task_ids == [task.id] and rep.unconfirmed == []
    assert not alive(pid) and stack.sandboxes[0].stopped
    assert stack.tasks.get(task.id).state is TaskState.CANCELLED
    await asyncio.wait_for(run, 5)
    assert keys(stack) == ["stop.requested", "stop.confirmed"]

async def test_stop_cancels_model_call_in_control_service(stack, conn):
    stop = make_stop(stack, conn)
    task, run = await start_long_task(stack, [("hang", 30)])
    await stop.stop_all("client")
    assert stack.model.cancelled == 1        # 控制服务里那次模型请求被取消了，不是等它 30 秒后自己回来
    await asyncio.wait_for(run, 5)

async def test_no_outgoing_after_stop(stack, conn):
    stop = make_stop(stack, conn)
    stack.registry.tool = FakeTool()
    # 模型调用卡 1 秒，晚到的结果里带着一个工具调用
    late = [ToolCallBlock(id="c1", name="Bash", input='{"file_path": "x"}')]
    task, run = await start_long_task(stack, [("hang", (1.0, late))])
    await stop.stop_all("client")
    await asyncio.wait_for(run, 10); await asyncio.sleep(1.5)
    assert stack.registry.tool.calls == []
    assert keys(stack) == ["stop.requested", "stop.confirmed"]

async def test_stop_with_nothing_running(stack, conn):
    rep = await make_stop(stack, conn).stop_all("client")
    assert rep.task_ids == [] and rep.unconfirmed == []
    assert conn.execute("SELECT count(*) FROM stop_requests WHERE finished_at IS NULL").fetchone()[0] == 0

async def test_startup_leftovers_retried_until_cleaned(stack, conn):
    stop = make_stop(stack, conn); results, calls = [False, True], []
    async def cleanup():
        calls.append(1); return results.pop(0)
    stop.adopt_startup_cleanup(cleanup)                          # 启动时旧进程没清掉
    assert stop.health_problem() == {"text_key": "health.old_procs", "params": {}}
    assert await stop.retry_cleanup_once() is False and calls == [1]
    assert await stop.retry_cleanup_once() is True and stop.health_problem() is None

class FakeJanitor:
    def __init__(self, ok): self.ok, self.calls = ok, []
    async def cleanup_tasks(self, ids):
        self.calls.append(list(ids)); return self.ok

async def test_unfinished_stop_is_completed_after_restart(stack, conn):
    from megent.cards import CardOption
    from megent.control.stop_record import record_stop
    task = await stack.submit("排着队的活")
    cards = CardService(conn, stack.notifier, lambda *a: asyncio.sleep(0))
    cid = await cards.create(task.id, "test", {"text": "选"}, [CardOption("a", label="一")])
    record_stop(stack.tasks, "feishu")                     # 上次：和去重记录一起提交了，清理还没做就崩了
    assert stack.tasks.get(task.id).state is TaskState.CANCELLED
    jan = FakeJanitor(ok=False)                            # 这次启动时容器还没清掉
    stop = StopController(stack.tasks, stack.runner, stack.supervisor, cards, stack.notifier,
                          model_gw=stack.model_gw, janitor=jan)
    assert await stop.resume_unfinished(procs_already_clean=False) == 1
    assert not cards.is_open(cid) and jan.calls == []      # 启动时不再等容器服务（第 3 步已经试过了）
    assert keys(stack)[-1] == "stop.incomplete" and stop.health_problem() is not None
    unfinished = lambda: conn.execute("SELECT count(*) FROM stop_requests WHERE finished_at IS NULL").fetchone()[0]
    assert unfinished() == 1                               # 再崩一次，下次启动还会接着补
    jan.ok = True
    assert await stop.retry_cleanup_once() is True and jan.calls == [[task.id]]
    assert keys(stack)[-1] == "stop.confirmed" and unfinished() == 0 and stop.health_problem() is None

async def test_unfinished_stop_after_clean_startup_is_confirmed_at_once(stack, conn):
    """第十八轮审阅：启动时已经清掉了上次的全部容器，就不用再等一遍。"""
    from megent.control.stop_record import record_stop
    await stack.submit("排着队的活")
    record_stop(stack.tasks, "feishu")
    jan = FakeJanitor(ok=False)
    stop = make_stop(stack, conn, janitor=jan)
    assert await stop.resume_unfinished(procs_already_clean=True) == 1
    assert jan.calls == [] and keys(stack)[-1] == "stop.confirmed" and stop.health_problem() is None

async def test_stop_during_sandbox_start(stack, conn, monkeypatch):
    stop = make_stop(stack, conn)
    stack.slow_sandbox["s"] = 2.0                         # 容器要 2 秒才起得来
    spawned = []
    real_spawn = stack.supervisor.spawn
    async def tracking_spawn(task_id, *a, **kw):
        spawned.append(task_id); return await real_spawn(task_id, *a, **kw)
    monkeypatch.setattr(stack.supervisor, "spawn", tracking_spawn)
    task = await stack.submit("要起容器的活")
    run = asyncio.create_task(stack.runner.run_one(task))
    for _ in range(100):
        if task.id in stack.runner.sandboxes:
            break
        await asyncio.sleep(0.02)
    await stop.stop_all("client")                         # 容器还在启动
    assert run.done()                                     # "已全部停下"发出时，run_one 已经收完尾
    assert await run is TaskState.CANCELLED
    assert spawned == []                                  # 没有起 agent
    assert stack.sandboxes[0].stopped and not stack.sandboxes[0].started
    assert task.id not in stack.runner.sandboxes
    assert keys(stack) == ["stop.requested", "stop.confirmed"]

async def test_stop_not_confirmed_when_container_stop_fails(stack, conn):
    stop = make_stop(stack, conn)
    stack.sandbox_stop_fails["v"] = True                  # 停容器的命令没能确认容器已经没了
    task, run = await start_long_task(stack, [("hang", 30)])
    rep = await stop.stop_all("client")
    assert rep.unconfirmed == [task.id]
    assert keys(stack) == ["stop.requested", "stop.incomplete"]          # 不说"已全部停下"
    assert stop.health_problem() == {"text_key": "health.stop_incomplete", "params": {"left": 1}}
    await asyncio.wait_for(run, 5)
    stack.sandboxes[0].stop_fails = False                 # 后来停掉了
    assert await stop.retry_cleanup_once() is True
    assert stop.health_problem() is None
    assert keys(stack) == ["stop.requested", "stop.incomplete", "stop.confirmed"]

async def test_hung_container_stop_still_reports_and_retries(stack, conn):
    """第十三轮审阅：容器服务没响应，停容器那一步一直不返回，"停"也不能卡在这里。"""
    import time
    stop = make_stop(stack, conn, confirm_timeout_s=0.3)
    stack.sandbox_stop_hangs["v"] = True
    task, run = await start_long_task(stack, [("hang", 30)])
    t0 = time.monotonic()
    rep = await asyncio.wait_for(stop.stop_all("client"), 10)
    assert time.monotonic() - t0 < 5                                    # 0.3 秒的上限 + 等收尾，不是一直卡着
    assert rep.unconfirmed == [task.id]
    assert keys(stack) == ["stop.requested", "stop.incomplete"]          # 照常告诉 Alex 还没确认停下
    await asyncio.wait_for(run, 5)                                       # run_one 自己停容器也有上限，能收尾
    t0 = time.monotonic()
    assert await asyncio.wait_for(stop.retry_cleanup_once(), 5) is False # 重试也有上限，不会卡死重试循环
    assert time.monotonic() - t0 < 3
    stack.sandboxes[0].stop_hangs = False                                # 容器服务恢复了
    assert await stop.retry_cleanup_once() is True
    assert keys(stack) == ["stop.requested", "stop.incomplete", "stop.confirmed"]
    assert stop.health_problem() is None

async def test_unkillable_agent_frees_the_slot_and_stays_tracked(stack, conn, monkeypatch):
    """第十七轮审阅：进程杀不掉、wait 永远不返回时，run_one 不能一直占着唯一的执行位。"""
    from agentscope.message import TextBlock
    stop = make_stop(stack, conn)
    real_kill, real_wait = stack.supervisor.kill, stack.supervisor.wait
    async def cannot_kill(h, grace_s=2.0): return False
    async def never_exits(h): await asyncio.Event().wait()
    monkeypatch.setattr(stack.supervisor, "wait", never_exits)
    task, run = await start_long_task(stack, [("hang", 30)])
    handle = stack.runner.handles[task.id]
    monkeypatch.setattr(stack.supervisor, "kill", cannot_kill)
    rep = await stop.stop_all("client")
    assert rep.unconfirmed == [task.id] and keys(stack) == ["stop.requested", "stop.incomplete"]
    await asyncio.wait_for(run, 10)                                   # run_one 收了尾，执行位空出来了
    assert stop.leftovers[task.id].handle is handle                   # 进程还记着，每 10 秒接着杀
    monkeypatch.setattr(stack.supervisor, "wait", real_wait)
    stack.model.script = [("ok", [TextBlock(text="好了")])]
    nxt = await stack.submit("下一件事")
    assert await asyncio.wait_for(stack.runner.run_one(nxt), 60) is TaskState.DONE
    monkeypatch.setattr(stack.supervisor, "kill", real_kill)          # 后来杀掉了
    assert await stop.retry_cleanup_once() is True
    assert not alive(handle.pid) and keys(stack)[-1] == "stop.confirmed"

async def test_adopt_fills_in_what_stop_did_not_have(stack, conn):
    """第十七轮审阅："停"在 spawn 途中记下的 handle 是空的，之后交过来的进程不能丢。"""
    stop = make_stop(stack, conn)
    sb, h = object(), object()
    stop.adopt("t1", None, sb); stop.leftovers["t1"] = type(stop.leftovers["t1"])(None, sb, "stop")
    stop.adopt("t1", h, None)
    left = stop.leftovers["t1"]
    assert left.handle is h and left.sandbox is sb and left.source == "stop"

async def test_stop_still_cleans_up_when_client_push_breaks(stack, conn):
    """第十六轮审阅：客户端推送出错，不能让"停"只改了状态、不去清理。"""
    stop = make_stop(stack, conn)
    async def broken(method, params): raise ConnectionResetError("client window closed")
    stack.notifier.push = broken
    task, run = await start_long_task(stack, [("hang", 30)])
    pid = stack.runner.handles[task.id].pid
    rep = await stop.stop_all("client")
    assert rep.unconfirmed == [] and not alive(pid) and stack.sandboxes[0].stopped
    assert keys(stack) == ["stop.requested", "stop.confirmed"]                 # 话照样记下、照样发飞书
    await asyncio.wait_for(run, 5)

async def test_stop_still_cleans_up_when_client_push_hangs(stack, conn):
    stop = make_stop(stack, conn)
    async def hang(method, params): await asyncio.Event().wait()            # 客户端卡住不读
    stack.notifier.push = hang
    task, run = await start_long_task(stack, [("hang", 30)])
    pid = stack.runner.handles[task.id].pid
    t0 = time.monotonic()
    rep = await asyncio.wait_for(stop.stop_all("client"), 10)
    assert time.monotonic() - t0 < 5 and rep.unconfirmed == [] and not alive(pid)
    assert keys(stack) == ["stop.requested", "stop.confirmed"]
    await asyncio.wait_for(run, 5)

async def test_second_stop_right_after_a_failed_one_is_not_reported_clean(stack, conn):
    """第十六轮审阅：第一次没停干净，马上再"停"一次，不能报"已全部停下：0 个任务"。"""
    stop = make_stop(stack, conn)
    stack.sandbox_stop_fails["v"] = True
    task, run = await start_long_task(stack, [("hang", 30)])
    assert (await stop.stop_all("client")).unconfirmed == [task.id]
    await asyncio.wait_for(run, 5)
    rep2 = await stop.stop_all("feishu")
    assert rep2.task_ids == []
    assert keys(stack) == ["stop.requested", "stop.incomplete", "stop.requested", "stop.still_cleaning"]
    unfinished = lambda: conn.execute("SELECT count(*) FROM stop_requests WHERE finished_at IS NULL").fetchone()[0]
    assert unfinished() >= 1
    stack.sandboxes[0].stop_fails = False                                     # 后来停掉了
    assert await stop.retry_cleanup_once() is True
    assert keys(stack)[-1] == "stop.confirmed" and keys(stack).count("stop.confirmed") == 1   # 两次"停"合说一句
    assert unfinished() == 0 and stop.health_problem() is None

async def test_stop_while_old_containers_remain_is_not_reported_clean(stack, conn):
    stop = make_stop(stack, conn); results = [False, True]
    async def cleanup(): return results.pop(0)
    stop.adopt_startup_cleanup(cleanup)                                       # 上次留下的容器还没清掉
    rep = await stop.stop_all("client")
    assert rep.task_ids == [] and keys(stack) == ["stop.requested", "stop.still_cleaning"]
    assert await stop.retry_cleanup_once() is False
    assert await stop.retry_cleanup_once() is True and keys(stack)[-1] == "stop.confirmed"

async def test_leftover_from_normal_finish_is_retried_until_gone(stack, conn):
    from agentscope.message import TextBlock
    stop = make_stop(stack, conn)
    stack.sandbox_stop_fails["v"] = True
    stack.model.script = [("ok", [TextBlock(text="好")])]
    task = await stack.submit("hi")
    assert await stack.runner.run_one(task) is TaskState.DONE         # 任务正常做完，但容器没确认停掉
    assert stop.health_problem() == {"text_key": "health.stop_incomplete", "params": {"left": 1}}
    assert await stop.retry_cleanup_once() is False                    # 还是停不掉：留在清单里
    stack.sandboxes[0].stop_fails = False
    assert await stop.retry_cleanup_once() is True and stop.health_problem() is None
    assert "stop.confirmed" not in keys(stack)                         # 不是"停"留下的，清掉了不用说话

async def test_stop_not_confirmed_when_cleanup_times_out(stack, conn, monkeypatch):
    stop = make_stop(stack, conn)
    task, run = await start_long_task(stack, [("hang", 30)])
    async def never_finishes(task_id, timeout_s): return False
    monkeypatch.setattr(stack.runner, "wait_finished", never_finishes)
    rep = await stop.stop_all("client")
    assert rep.unconfirmed == [task.id] and keys(stack)[-1] == "stop.incomplete"
    await asyncio.wait_for(run, 5)

import pytest

async def test_only_import_running_and_its_container_will_not_stop(conn, tasks):
    from types import SimpleNamespace
    from megent.outbox import Notifier
    from tests.fakes import FakeTaskSandbox

    box = FakeTaskSandbox("im_1", 1, None, stop_fails=True)
    handed_off = False

    async def import_cancel():
        nonlocal handed_off
        if handed_off:
            return []
        handed_off = True
        return [("import:im_1", box)]

    async def wait_finished(*args, **kwargs):
        return True

    async def push(*args):
        pass

    runner = SimpleNamespace(handles={}, sandboxes={}, wait_finished=wait_finished)
    notifier = Notifier(conn, lambda: [], push)
    ctl = StopController(tasks, runner, None, None, notifier, extra_stoppers=[import_cancel])
    report = await ctl.stop_all("client")
    assert report.task_ids == [] and report.unconfirmed == ["import:im_1"] and box.stopped
    assert not any(row[0] == "stop.confirmed" for row in conn.execute(
        "SELECT json_extract(body, '$.text_key') FROM outgoing"))
    assert not ctl.all_clear()
    assert (await ctl.stop_all("client")).unconfirmed == ["import:im_1"]
    box.stop_fails = False
    assert await ctl.retry_cleanup_once() is True
    assert conn.execute("SELECT json_extract(body, '$.text_key') FROM outgoing ORDER BY id DESC").fetchone() == (
        "stop.confirmed",)
