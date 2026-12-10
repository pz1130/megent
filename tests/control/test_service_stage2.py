import asyncio
import json
import secrets
from contextlib import closing
from itertools import count
from pathlib import Path
from types import SimpleNamespace

import pytest
from agentscope.message import TextBlock, ToolCallBlock

from megent.agent_runner.__main__ import EXIT_ERROR, run as run_agent
from megent.control.supervisor import AgentHandle, Supervisor
from megent.db import connect, migrate
from megent.history.store import HistoryStore
from megent.outbox import render_text
from megent.rpc.peer import PeerInfo
from megent.rpc.protocol import STALE_LEASE, UNAUTHORIZED, RpcError
from megent.rpc.server import RpcServer
from megent.settings import Settings
from megent.tasks.store import StaleLease, TaskState, TaskStore
from tests.fakes import FakeKeychain, FakeSmtp, FakeTaskSandbox, ScriptedModel


@pytest.fixture
def in_process_service_factory(monkeypatch, running_service_factory):
    """Run the real agent and handlers without binding Unix sockets or starting child processes."""
    listeners = {}
    next_pid = count(1)

    async def start(server):
        listeners[server.socket_path] = server

    async def close(server):
        listeners.pop(server.socket_path, None)

    async def spawn(supervisor, task_id, bootstrap):
        pid = next(next_pid)
        token = secrets.token_urlsafe(32)
        process = SimpleNamespace(returncode=None)
        handle = AgentHandle(pid, task_id, token, process)
        supervisor._handles[pid] = handle

        async def rpc_factory(path):
            server = listeners[Path(path)]
            principal = await server.authorizer.authorize(PeerInfo(pid, b""))
            assert principal is not None

            async def call(method, params=None, timeout=None):
                if method not in server.allowed[principal.kind]:
                    raise RpcError(UNAUTHORIZED, "unauthorized")
                try:
                    return await server.handlers[method](principal, params or {})
                except StaleLease:
                    raise RpcError(STALE_LEASE, "stale lease") from None

            async def close():
                pass

            return SimpleNamespace(call=call, close=close, closed=asyncio.Event())

        async def run():
            try:
                process.returncode = await run_agent({**bootstrap, "hello_token": token}, rpc_factory=rpc_factory)
            finally:
                if process.returncode is None:
                    process.returncode = EXIT_ERROR
            return process.returncode

        process.task = asyncio.create_task(run())
        return handle

    async def wait(supervisor, handle):
        return await asyncio.shield(handle.process.task)

    async def kill(supervisor, handle):
        handle.process.task.cancel()
        await asyncio.gather(handle.process.task, return_exceptions=True)
        return True

    monkeypatch.setattr(RpcServer, "start", start)
    monkeypatch.setattr(RpcServer, "close", close)
    monkeypatch.setattr(Supervisor, "spawn", spawn)
    monkeypatch.setattr(Supervisor, "wait", wait)
    monkeypatch.setattr(Supervisor, "kill", kill)
    return running_service_factory


def preset(home, **overrides):
    with closing(connect(home.db)) as conn:
        migrate(conn)
        settings = Settings(conn)
        settings.set("models.providers", [
            {"id": "anthropic", "kind": "anthropic", "context_size": 100000, "base_url": None},
        ])
        settings.set("models.slots", {
            "work": {"provider": "anthropic", "model": "work"},
            "background": {"provider": "anthropic", "model": "background"},
            "screen": None,
        })
        settings.set("models.thinking_caps", {
            "anthropic||work": {
                "off": True, "effort": True, "on_shape": "adaptive", "off_shape": "disabled",
                "checked_at": "2026-11-26T00:00:00Z",
            },
        })
        settings.set("prompts.task_version", "stage2-1")
        for key, value in overrides.items():
            settings.set(key.replace("__", "."), value)


def deps(work=None, background=None, *, smtp=None):
    models = {"work": work or ScriptedModel(), "background": background or ScriptedModel()}
    return {
        "model_factory": lambda provider, name, key, **kwargs: models[name],
        "keychain": FakeKeychain({"model:anthropic": "k" * 20}),
        "sandbox_factory": FakeTaskSandbox,
        "smtp": smtp if smtp is not None else FakeSmtp(),
    }


def tool_call(n, name, args):
    return "ok", [ToolCallBlock(id=f"c{n}", name=name, input=json.dumps(args, ensure_ascii=False))]


async def test_service_runs_stage2_task_end_to_end(in_process_service_factory, home):
    preset(home)
    work = ScriptedModel([
        tool_call(1, "Plan", {"steps": [{"text": "回答", "done": True}]}),
        tool_call(2, "Deliver", {"unverified": ["回答了"]}),
    ])
    profile = {"task_type": "message", "recipient": None, "purpose": "reply", "language": "zh"}
    background = ScriptedModel([("ok", [TextBlock(text=json.dumps(profile))])])
    async with in_process_service_factory(**deps(work, background)) as svc:
        sent = await svc.client_api.call("chat.send", {"client_msg_id": "m1", "text": "随便回一句"})
        tid = sent["task_id"]
        async with asyncio.timeout(5):
            while svc.tasks.get(tid).state not in (TaskState.DONE, TaskState.FAILED, TaskState.PAUSED):
                await asyncio.sleep(0.01)
        assert svc.tasks.get(tid).state is TaskState.DONE
        body, = svc.conn.execute("SELECT body FROM outgoing WHERE task_id=? AND purpose='delivery'", (tid,)).fetchone()
        assert "做完但没核实的" in render_text(json.loads(body))
        assert "参考了 0 条记忆" in render_text(json.loads(body))
        assert svc.conn.execute("SELECT task_type FROM task_profiles WHERE task_id=?", (tid,)).fetchone() == ("message",)
        assert svc.conn.execute("SELECT tool FROM tool_calls WHERE task_id=? AND outcome='ok' ORDER BY id",
                                (tid,)).fetchall() == [("Plan",), ("Deliver",)]


async def test_hook_order(in_process_service_factory, home):
    preset(home)
    async with in_process_service_factory(**deps()) as svc:
        assert [h.__qualname__ for h in svc.turns._end_hooks] == [
            "Inbox.end_hook", "AskService.end_hook", "DeliverService.fast_end_hook", "DeliverService.end_hook"]
        assert [h.__qualname__.split(".")[0] for h in svc.turns._step_hooks] == [
            "HostNotes", "Inbox", "AskService", "CapGuard", "HabitApplier",
        ]


async def test_pause_while_profiling_parks_task_before_sandbox(in_process_service_factory, home):
    from megent.habits.profile import TaskProfiler

    preset(home)
    started, release = asyncio.Event(), asyncio.Event()

    async def profile(self, task):
        started.set()
        await release.wait()

    work = ScriptedModel()
    sandboxes = []

    def sandbox_factory(*args):
        sandboxes.append(args[0])
        return FakeTaskSandbox(*args)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(TaskProfiler, "ensure", profile)
        service_deps = {**deps(work), "sandbox_factory": sandbox_factory}
        async with in_process_service_factory(**service_deps) as svc:
            sent = await svc.client_api.call("chat.send", {"client_msg_id": "m1", "text": "写一份报告"})
            await asyncio.wait_for(started.wait(), 2)
            await svc.client_api.call("pause.all", {})
            release.set()
            assert await svc.runner.wait_finished(sent["task_id"], 2)
            assert svc.tasks.get(sent["task_id"]).state is TaskState.PAUSED
            assert work.calls == sandboxes == []


async def test_shutdown_awaits_mail_eval_before_closing_database(in_process_service_factory, home, monkeypatch):
    from megent.exam.sent_swap import SentSwap

    preset(home)
    started, finished = asyncio.Event(), asyncio.Event()

    async def swap(self):
        started.set()
        try:
            await asyncio.Future()
        finally:
            assert self.conn.execute("SELECT 1").fetchone() == (1,)
            finished.set()

    monkeypatch.setattr(SentSwap, "swap", swap)
    async with in_process_service_factory(**deps()):
        await asyncio.wait_for(started.wait(), 2)
    assert finished.is_set()


async def test_shutdown_parks_running_task_with_note(in_process_service_factory, home):
    preset(home, system__paused_all={"by": "user", "reason": "pause_all", "at": "x"})
    async with in_process_service_factory(**deps()) as svc:
        task = svc.tasks.create(svc.history.new_session("p"), "做到一半", "client", prompt_version="stage2-1")
        svc.tasks.transition(task.id, TaskState.RUNNING, "test")

    with closing(connect(home.db)) as conn:
        assert conn.execute("SELECT state FROM tasks WHERE id=?", (task.id,)).fetchone() == ("queued",)
        note, = conn.execute("SELECT content FROM entries WHERE session_id=? AND kind='system_note' ORDER BY id DESC",
                             (task.session_id,)).fetchone()
        assert "控制服务关闭" in json.loads(note)["text"]


async def test_pause_survives_service_restart(in_process_service_factory, home):
    preset(home)
    async with in_process_service_factory(**deps()) as svc:
        await svc.client_api.call("pause.all", {})
    work, bg = ScriptedModel(), ScriptedModel()
    async with in_process_service_factory(**deps(work, bg)) as svc:
        assert svc.settings.get("system.paused_all") is not None
        sent = await svc.client_api.call("chat.send", {"client_msg_id": "m2", "text": "新活"})
        # Give the production scheduler a chance to pick up the task after its enqueue wakeup.
        await asyncio.sleep(0.05)
        assert svc.tasks.get(sent["task_id"]).state is TaskState.QUEUED
        assert work.calls == bg.calls == []


async def test_command_priority_specific_before_generic_before_schedule_cue(in_process_service_factory, home):
    preset(home, system__paused_all={"by": "user", "reason": "pause_all", "at": "x"})
    async with in_process_service_factory(**deps()) as svc:
        def kind(text):
            routed = svc.commands.classify(text)
            return routed.kind if routed else None

        assert kind("暂停学习习惯") == "habit_learning_pause"
        assert kind("暂停第1个定时任务") == "schedule_pause"
        assert kind("暂停审计那个") == "pause"
        assert kind("暂停每周一那个") == "pause"
        assert kind("继续把第三节展开") is None
        svc.tasks.create(svc.history.new_session("p"), "把第三节展开", "client")
        assert kind("继续把第三节展开") == "continue"
        assert kind("继续上次的报告") is None
        assert kind("stop using bullet points") is None
        svc.tasks.create(svc.history.new_session("p"), "weekly report", "client")
        assert kind("stop weekly report") == "stop_one"
        assert kind("每周一早上 8 点，把上周审计相关的邮件总结发我") == "schedule_maybe"


async def test_menu_pause_all_and_continue(in_process_service_factory, home):
    preset(home)
    async with in_process_service_factory(**deps()) as svc:
        await svc.menu_actions["pause_all"]()
        assert svc.settings.get("system.paused_all") is not None
        await svc.menu_actions["continue"]()
        assert svc.settings.get("system.paused_all") is None


async def test_wiring_details(in_process_service_factory, home):
    preset(home, system__paused_all={"by": "user", "reason": "pause_all", "at": "x"})
    async with in_process_service_factory(**deps()) as svc:
        assert {"exam_estimate_sent", "exam_estimate_rollout", "exam_estimate_bg"} <= set(svc.cards._handlers)
        assert svc.forgetter.entry_drops and svc.forgetter.any_drops
        assert not any(p["text_key"] == "health.budget_unset" for p in svc.health.problems())   # 不设上限了，也不再提醒
        assert svc.stop_ctl.inbox is not None and svc.commands.stop is svc.stop_ctl
        first = svc.tasks.create(svc.history.new_session("p"), "保留", "client")
        second = svc.tasks.create(svc.history.new_session("p"), "取消", "client")
        assert await svc.client_api.call("task.stop", {"task_id": second.id}) == {"ok": True}
        assert svc.tasks.get(first.id).state is TaskState.QUEUED
        assert svc.tasks.get(second.id).state is TaskState.CANCELLED


async def test_startup_removes_leftover_download_dirs(in_process_service_factory, home):
    preset(home)
    leftover = home.pkg_cache / ".tmp-deadbeef"
    leftover.mkdir(parents=True)
    async with in_process_service_factory(**deps()):
        assert not leftover.exists()


async def test_startup_verifies_interrupted_actions_before_opening_listeners(
        in_process_service_factory, home, monkeypatch, redactor):
    from megent.harness.budget import Budget
    from megent.mail.tools import MailTools

    preset(home, system__paused_all={"by": "user", "reason": "pause_all", "at": "x"})
    with closing(connect(home.db)) as conn:
        history = HistoryStore(conn, redactor)
        tasks = TaskStore(conn)
        task = tasks.create(history.new_session("p"), "做到一半", "client", prompt_version="stage2-1")
        tasks.transition(task.id, TaskState.RUNNING, "test")
        budget = Budget(conn, Settings(conn))
        budget.reserve(f"task:{task.id}", "anthropic", 1000, 1000)
        budget.mark_dispatched(budget.reserve(f"task:{task.id}", "anthropic", 1000, 1000))

    events = []
    async def verify(self, tid):
        with closing(connect(home.db)) as conn:
            assert conn.execute("SELECT status FROM model_reservations ORDER BY id").fetchall() == [
                ("released",), ("settled",),
            ]
        events.append(("verify", tid))
        return ["上一次存的邮件草稿已确认"]

    start = RpcServer.start
    async def start_and_record(server):
        events.append(("listen", server.socket_path.name))
        await start(server)

    monkeypatch.setattr(MailTools, "verify", verify)
    monkeypatch.setattr(RpcServer, "start", start_and_record)
    async with in_process_service_factory(**deps()) as svc:
        assert events == [("verify", task.id), ("listen", "agent.sock"), ("listen", "client.sock")]
        assert svc.tasks.get(task.id).state is TaskState.QUEUED
        assert "上一次存的邮件草稿已确认" in svc.history.path_to_root(task.session_id)[-1].content["text"]


async def test_quarantine_does_not_launch_stage2_background_workers(in_process_service_factory, home, monkeypatch):
    from megent.control import service
    from megent.harness.hints import ResumeHints
    from megent.harness.summary import TaskSummaries
    from megent.mail.learn import FileLearner
    from megent.mail.sync import MailSync
    from megent.schedules.runner import ScheduleRunner

    preset(home)
    launched = []

    def failed_recovery(*args):
        raise RuntimeError("local recovery failed")

    async def record_start(worker, *args):
        launched.append(type(worker).__name__)

    monkeypatch.setattr(service, "finish_quarantine", failed_recovery)
    for worker in (ResumeHints, TaskSummaries, FileLearner, MailSync, ScheduleRunner):
        monkeypatch.setattr(worker, "run_forever", record_start)

    async with in_process_service_factory(**deps()) as svc:
        await asyncio.sleep(0)
        assert svc.settings.get("system.quarantine") is True
        assert launched == []
