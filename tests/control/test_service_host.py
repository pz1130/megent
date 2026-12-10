"""Host execution backend wiring and cleanup verification in ControlService."""
from __future__ import annotations

import asyncio
import importlib
import subprocess
import sys
from contextlib import closing

import pytest
from agentscope.message import TextBlock

from megent.db import connect, migrate
from megent.history.store import HistoryStore
from megent.hostrun.procs import MARKER_ENV, ProcRegistry
from megent.secrets.redact import Redactor
from megent.tasks.store import TaskState, TaskStore
from tests.control.test_service_stage2 import deps, in_process_service_factory, preset, tool_call
from tests.fakes import ScriptedModel


async def test_no_container_code_left():
    for mod in ("megent.sandbox.container_cli", "megent.sandbox.janitor", "megent.sandbox.flags"):
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module(mod)


@pytest.mark.hostsandbox
async def test_startup_cleanup_kills_previous_instance_commands(in_process_service_factory, home):
    preset(home)
    old = ProcRegistry(home, "boot-old")
    p = subprocess.Popen(
        [sys.executable, "-I", "-c", "import time; time.sleep(60)"],
        env={"PATH": "/usr/bin:/bin", MARKER_ENV: old.marker("t_x", 1)},
        start_new_session=True,
    )
    try:
        old.note_root("t_x", p.pid)
        async with in_process_service_factory(**deps()) as svc:
            assert svc.startup_clean is True
            assert await asyncio.to_thread(p.wait, 10) is not None
    finally:
        if p.poll() is None:
            p.kill()
            p.wait(timeout=5)


@pytest.mark.hostsandbox
async def test_task_command_runs_on_the_mac(in_process_service_factory, home):
    preset(home)
    entered = asyncio.Event()
    release = asyncio.Event()

    class HoldingModel(ScriptedModel):
        async def __call__(self, *args, **kwargs):
            if not entered.is_set():
                entered.set()
                await release.wait()
            return await super().__call__(*args, **kwargs)

    work = HoldingModel([
        tool_call(1, "Plan", {"steps": [{"text": "查系统", "done": True}]}),
        tool_call(2, "Deliver", {"unverified": ["完成"]}),
    ])
    d = deps(work=work)
    d.pop("sandbox_factory")
    async with in_process_service_factory(**d) as svc:
        sent = await svc.client_api.call(
            "chat.send",
            {"client_msg_id": "m_mac", "text": "查一下系统", "new_conversation": True},
        )
        tid = sent["task_id"]
        await asyncio.wait_for(entered.wait(), timeout=10)
        sb = svc.runner.sandbox_for(tid)
        assert sb is not None
        r = await sb.backend.exec_shell(["/bin/sh", "-c", "uname -s; pwd"])
        lines = r.stdout.decode().splitlines()
        assert lines[0] == "Darwin"
        assert lines[1] == str(home.task_dirs(tid).work.resolve())
        release.set()
        for _ in range(100):
            if svc.tasks.get(tid).state is TaskState.DONE:
                break
            await asyncio.sleep(0.05)
        assert svc.tasks.get(tid).state is TaskState.DONE


async def test_unclean_task_skipped_on_resume_and_reported_in_health(
    in_process_service_factory, home, monkeypatch
):
    preset(home)
    with closing(connect(home.db)) as conn:
        history = HistoryStore(conn, Redactor())
        tasks = TaskStore(conn)
        task = tasks.create(history.new_session("p"), "未停干净的任务", "client")
        tasks.transition(task.id, TaskState.RUNNING, "start")
        conn.commit()

    async def fake_stop(self, *, task_id=None, other_boots=False, job=None, term_wait_s=3.0):
        if other_boots:
            self._unclean.add(task.id)
            return False
        return True

    monkeypatch.setattr(ProcRegistry, "stop", fake_stop)
    async with in_process_service_factory(**deps()) as svc:
        assert svc.startup_clean is False
        assert svc.tasks.get(task.id).state is TaskState.RUNNING
        assert any(
            p["text_key"] == "health.procs_unclean" and p["params"] == {"title": "未停干净的任务"}
            for p in svc.health.problems()
        )


async def test_host_run_upgrade_removes_pkg_cache(in_process_service_factory, home):
    preset(home)
    leftover = home.pkg_cache / ".tmp-deadbeef"
    leftover.mkdir(parents=True)
    async with in_process_service_factory(**deps()) as svc:
        assert not home.pkg_cache.exists()
        assert svc.conn.execute(
            "SELECT 1 FROM migration_tasks WHERE name='host_run_upgrade'"
        ).fetchone() is not None
