import asyncio
import json
from types import SimpleNamespace
import pytest
from agentscope.message import TextBlock, ToolCallBlock
from agentscope.tool import ToolChunk
from agentscope.tool._builtin._backend import BackendBase, ExecResult
from megent.harness import limits
from megent.harness.jobs import JOB_KEY, Jobs, job_key_for
from megent.hostrun.backend import EXIT_OUTPUT_TOO_LARGE, EXIT_TIMEOUT
from megent.hostrun.procs import ProcId
from megent.tools.gateway import _final_chunk
from megent.tools.registry import ToolRegistry


class FakeProcRegistry:
    """Mock ProcRegistry returning configurable alive sets and stop confirmations."""

    def __init__(self, *, alive: bool = False, stop_returns: bool = True, hang_stop: bool = False):
        self.alive = alive
        self.stop_returns = stop_returns
        self.hang_stop = hang_stop
        self.checks = 0
        self.stops: list[tuple[str | None, str | None]] = []

    def find(self, *, task_id=None, other_boots=False, job=None):
        del other_boots
        self.checks += 1
        return {ProcId(1, 1.0)} if self.alive else set()

    async def stop(self, *, task_id=None, other_boots=False, job=None, term_wait_s=0.0):
        del other_boots, term_wait_s
        self.stops.append((task_id, job))
        if self.hang_stop:
            await asyncio.sleep(3600)
        if self.stop_returns:
            self.alive = False
            return True
        return False


@pytest.fixture
def jobs(conn, home, monkeypatch):
    monkeypatch.setattr(limits, "BACKGROUND_AFTER_S", 0.05)
    return Jobs(conn, home, sandbox_for=lambda tid: None, registry=FakeProcRegistry())


async def test_fast_command_returns_directly(jobs):
    async def fast():
        return ToolChunk(content=[TextBlock(text="ok")], state="success", is_last=True)

    chunk, job = await jobs.run_bash("t1", 1, 1, "c1", fast)
    assert job is None and chunk.content[0].text == "ok"


async def test_slow_command_becomes_job_and_finishes(jobs, home):
    gate = asyncio.Event()

    async def slow():
        await gate.wait()
        return ToolChunk(
            content=[TextBlock(text="done output")],
            state="success",
            is_last=True,
            metadata={"exit_code": 0},
        )

    chunk, job = await jobs.run_bash("t1", 1, 1, "c1", slow)
    assert chunk is None and job == "j1"
    text, outcome = await jobs.wait("t1", "j1", 0.01)
    assert "还在跑" in text and outcome == "pending"
    gate.set()
    text, outcome = await jobs.wait("t1", "j1", 5)
    assert "结束了，退出码 0" in text and "done output" in text and outcome == "ok"
    assert (home.task_dirs("t1").jobs / "j1.out").read_text() == "done output"


async def test_numbering_per_task_and_lost_on_run_end(jobs):
    async def never():
        await asyncio.sleep(3600)

    _, j1 = await jobs.run_bash("t1", 1, 1, "c1", never)
    _, j2 = await jobs.run_bash("t1", 1, 2, "c2", never)
    _, k1 = await jobs.run_bash("t2", 1, 3, "c3", never)
    assert (j1, j2, k1) == ("j1", "j2", "j1")
    assert jobs.stop_all_for("t1") == 2
    assert jobs._status("t1", "j1")[0] == "lost"
    jobs.stop_all_for("t2")


@pytest.fixture
def fast_stop(monkeypatch):
    monkeypatch.setattr(limits, "BACKGROUND_AFTER_S", 0.05)
    monkeypatch.setattr(limits, "JOB_STOP_GRACE_S", 0.05)
    monkeypatch.setattr(limits, "JOB_KILL_WAIT_S", 0.05)
    monkeypatch.setattr(limits, "JOB_STOP_POLL_S", 0.01)


async def test_stop_stops_registered_job_processes(conn, home, fast_stop):
    reg = FakeProcRegistry(alive=True, stop_returns=True)
    jobs = Jobs(conn, home, sandbox_for=lambda tid: SimpleNamespace(backend=None), registry=reg)

    async def never():
        await asyncio.sleep(3600)

    _, j = await jobs.run_bash("t4", 1, 1, "c1", never)
    text, outcome = await jobs.stop("t4", j)
    assert reg.stops == [("t4", "c1")] and "已停掉" in text and outcome == "error"
    assert jobs._status("t4", j)[0] == "stopped"


async def test_stop_not_recorded_when_process_survives(conn, home, fast_stop):
    reg = FakeProcRegistry(alive=True, stop_returns=False)
    jobs = Jobs(conn, home, sandbox_for=lambda tid: SimpleNamespace(backend=None), registry=reg)

    async def never():
        await asyncio.sleep(3600)

    _, j = await jobs.run_bash("t5", 1, 1, "c1", never)
    text, outcome = await jobs.stop("t5", j)
    assert "没能停下来" in text and outcome == "error"
    assert jobs._status("t5", j)[0] == "running"
    assert conn.execute("SELECT status FROM bg_jobs WHERE task_id='t5'").fetchone()[0] == "running"
    jobs.stop_all_for("t5")


async def test_failed_or_lost_job_is_error(jobs):
    async def fails():
        await asyncio.sleep(0.1)
        return ToolChunk(
            content=[TextBlock(text="1 failed")],
            state="success",
            is_last=True,
            metadata={"exit_code": 1},
        )

    _, j = await jobs.run_bash("t3", 1, 1, "c1", fails)
    text, outcome = await jobs.wait("t3", j, 5)
    assert "退出码 1" in text and outcome == "error"

    async def never():
        await asyncio.sleep(3600)

    _, j2 = await jobs.run_bash("t3", 1, 2, "c2", never)
    jobs.stop_all_for("t3")
    assert (await jobs.wait("t3", j2, 0.01))[1] == "error"


async def test_backgrounded_bash_is_recorded_pending(harness2, home, monkeypatch):
    h = harness2
    monkeypatch.setattr(limits, "BACKGROUND_AFTER_S", 0.05)
    h.api.tool_gw._jobs = Jobs(h.conn, home, sandbox_for=lambda tid: None, registry=FakeProcRegistry())
    h.runner._jobs = h.api.tool_gw._jobs
    seen = []

    class SlowTool:
        async def __call__(self, **kwargs):
            seen.append(JOB_KEY.get())
            await asyncio.sleep(3600)

    h.registry.tool = SlowTool()
    task = await h.submit("跑长测试")
    h.model.script = [
        ("ok", [ToolCallBlock(id="c1", name="Bash", input='{"file_path": "x"}')]),
        (
            "ok",
            [
                ToolCallBlock(
                    id="d",
                    name="Deliver",
                    input=json.dumps({"verified": [{"text": "测试通过", "records": [1]}]}),
                )
            ],
        ),
    ]
    await h.runner.run_one(h.tasks.get(task.id))
    rec = h.calls.get(1)
    assert rec.tool == "Bash" and rec.outcome == "pending" and rec.exit_code is None
    row = h.conn.execute("SELECT verified, unverified FROM deliveries WHERE task_id=?", (task.id,)).fetchone()
    assert json.loads(row[0]) == [] and json.loads(row[1])[0]["why"] == "unfinished_record"
    assert seen == ["c1"] and JOB_KEY.get() is None
    assert h.conn.execute("SELECT id, status, tool_call_id FROM bg_jobs WHERE task_id=?", (task.id,)).fetchone() == (
        "j1",
        "lost",
        1,
    )


async def test_job_wait_ok_record_can_back_verified_delivery(harness2, home, monkeypatch):
    h = harness2
    monkeypatch.setattr(limits, "BACKGROUND_AFTER_S", 0.05)
    jobs = Jobs(h.conn, home, sandbox_for=lambda tid: None, registry=FakeProcRegistry())
    jobs.register(h.api.tool_gw._service)
    h.api.tool_gw._jobs = h.runner._jobs = jobs

    class SlowThenDone:
        async def __call__(self, **kwargs):
            await asyncio.sleep(0.3)
            return ToolChunk(content=[TextBlock(text="12 passed")], state="running", is_last=True)

    h.registry.tool = SlowThenDone()
    task = await h.submit("跑长测试")
    h.conn.execute(
        "UPDATE tasks SET open_groups=? WHERE id=?",
        (json.dumps(["files_and_shell", "memory", "plan", "ask", "deliver", "jobs"]), task.id),
    )
    h.model.script = [
        ("ok", [ToolCallBlock(id="c1", name="Bash", input='{"file_path": "x"}')]),
        ("ok", [ToolCallBlock(id="w", name="JobWait", input='{"job_id": "j1", "timeout_s": 5}')]),
        (
            "ok",
            [
                ToolCallBlock(
                    id="d",
                    name="Deliver",
                    input=json.dumps({"verified": [{"text": "测试通过", "records": [2]}]}),
                )
            ],
        ),
    ]
    await h.runner.run_one(h.tasks.get(task.id))
    assert h.calls.get(1).outcome == "pending"
    wait_rec = h.calls.get(2)
    assert wait_rec.tool == "JobWait" and wait_rec.outcome == "ok" and wait_rec.exit_code == 0
    row = h.conn.execute("SELECT verified FROM deliveries WHERE task_id=?", (task.id,)).fetchone()
    assert json.loads(row[0])[0]["records"] == [2]


async def test_job_tools_outcomes_via_service(conn, home, monkeypatch):
    from agentscope.message import ToolResultState
    from megent.tools.service_tools import ServiceTools

    monkeypatch.setattr(limits, "BACKGROUND_AFTER_S", 0.05)
    jobs = Jobs(conn, home, sandbox_for=lambda tid: None, registry=FakeProcRegistry())
    service = ServiceTools(recall=None)
    jobs.register(service)
    lease = SimpleNamespace(task_id="t6", generation=1)

    async def never():
        await asyncio.sleep(3600)

    await jobs.run_bash("t6", 1, 1, "c1", never)
    out = await service.invoke(lease, None, "JobStatus", {"job_id": "j1"}, 2)
    assert out.text.startswith("j1：还在跑（已跑 ") and out.outcome == "pending"
    assert out.state == ToolResultState.SUCCESS
    out = await service.invoke(lease, None, "JobStop", {"job_id": "j1"}, 3)
    assert out.text == "j1 已停掉。" and out.outcome == "error" and out.state == ToolResultState.ERROR
    out = await service.invoke(lease, None, "JobStatus", {"job_id": "j9"}, 4)
    assert out.outcome == "error"


async def test_output_capped_and_exit_code_from_state(conn, home, monkeypatch):
    monkeypatch.setattr(limits, "BACKGROUND_AFTER_S", 0.05)
    monkeypatch.setattr(limits, "JOB_OUTPUT_MAX_BYTES", 10)
    jobs = Jobs(conn, home, sandbox_for=lambda tid: None, registry=FakeProcRegistry())

    async def errs():
        await asyncio.sleep(0.1)
        return ToolChunk(content=[TextBlock(text="0123456789abcdef")], state="error", is_last=True)

    _, j = await jobs.run_bash("t7", 1, 1, "c1", errs)
    text, outcome = await jobs.wait("t7", j, 5)
    assert "退出码 1" in text and outcome == "error"
    assert len((home.task_dirs("t7").jobs / "j1.out").read_bytes()) <= 10


async def test_cancelled_run_bash_does_not_leak_the_command(jobs):
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def never():
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    caller = asyncio.create_task(jobs.run_bash("t8", 1, 1, "c1", never))
    await started.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    await asyncio.wait_for(cancelled.wait(), 1)


def test_job_key_path_is_safe():
    assert job_key_for("toolu_01AbC-9") == "toolu_01AbC-9"
    for bad in ("../../etc/x", "a/b", "", "x" * 300, "a b"):
        k = job_key_for(bad)
        assert k.startswith("h") and "/" not in k and ".." not in k and " " not in k


class FakeBackend(BackendBase):
    workdir = "/w"

    def __init__(self, result: ExecResult, delay: float = 0.1):
        self.result = result
        self.delay = delay
        self.commands = []

    async def exec_shell(self, command, *, cwd=None, timeout=None, stdin=None):
        del cwd, timeout, stdin
        self.commands.append(command)
        await asyncio.sleep(self.delay)
        return self.result

    async def read_file(self, path):
        raise NotImplementedError

    async def write_file(self, path, data):
        raise NotImplementedError


async def _bash_job(conn, home, result: ExecResult, reg: FakeProcRegistry, task_id="t9"):
    backend = FakeBackend(result)
    sb = SimpleNamespace(backend=backend)
    jobs = Jobs(conn, home, sandbox_for=lambda tid: sb, registry=reg)
    tool = ToolRegistry().make("Bash", backend)

    async def execute():
        return await _final_chunk(await tool(command="pytest"))

    token = JOB_KEY.set(job_key_for("c1"))
    try:
        chunk, job = await jobs.run_bash(task_id, 1, 1, "c1", execute)
    finally:
        JOB_KEY.reset(token)
    assert chunk is None and job == "j1" and backend.commands
    return jobs, job


async def test_real_bash_timeout_recorded_only_after_group_gone(conn, home, fast_stop):
    reg = FakeProcRegistry(alive=True, stop_returns=True)
    jobs, j = await _bash_job(conn, home, ExecResult(exit_code=EXIT_TIMEOUT, stdout=b"", stderr=b"timeout"), reg)
    text, outcome = await jobs.wait("t9", j, 5)
    assert reg.stops == [("t9", "c1")] and "结束了，退出码 1" in text and outcome == "error"
    assert jobs._status("t9", j) == ("done", 1)


async def test_real_bash_output_too_large_is_confirmed_too(conn, home, fast_stop):
    reg = FakeProcRegistry(alive=True, stop_returns=True)
    jobs, j = await _bash_job(
        conn,
        home,
        ExecResult(exit_code=EXIT_OUTPUT_TOO_LARGE, stdout=b"x" * 10, stderr=b"\nmegent: output exceeded 10"),
        reg,
    )
    text, outcome = await jobs.wait("t9", j, 5)
    assert reg.stops == [("t9", "c1")] and jobs._status("t9", j) == ("done", 1) and outcome == "error"


async def test_normal_exit_with_group_gone_records_done_without_signals(conn, home, fast_stop):
    reg = FakeProcRegistry(alive=False)
    jobs, j = await _bash_job(conn, home, ExecResult(exit_code=0, stdout=b"12 passed\n", stderr=b""), reg)
    text, outcome = await jobs.wait("t9", j, 5)
    assert reg.stops == [] and reg.checks == 1
    assert "结束了，退出码 0" in text and "12 passed" in text and outcome == "ok"


async def test_normal_exit_with_leftover_children_runs_confirmation(conn, home, fast_stop):
    reg = FakeProcRegistry(alive=True, stop_returns=True)
    jobs, j = await _bash_job(conn, home, ExecResult(exit_code=0, stdout=b"ok\n", stderr=b""), reg)
    text, outcome = await jobs.wait("t9", j, 5)
    assert reg.stops == [("t9", "c1")] and jobs._status("t9", j) == ("done", 0) and outcome == "ok"


async def test_timed_out_group_that_survives_kill_stays_running_and_reachable(conn, home, fast_stop):
    reg = FakeProcRegistry(alive=True, stop_returns=False)
    jobs, j = await _bash_job(conn, home, ExecResult(exit_code=EXIT_TIMEOUT, stdout=b"", stderr=b"timeout"), reg)
    text, outcome = await jobs.wait("t9", j, 0.5)
    assert reg.stops == [("t9", "c1")] and "还在跑" in text and outcome == "pending"
    assert conn.execute("SELECT status FROM bg_jobs WHERE task_id='t9'").fetchone()[0] == "running"
    assert jobs.describe("t9", j)[1] == "pending"
    text, outcome = await jobs.stop("t9", j)
    assert "没能停下来" in text
    await asyncio.sleep(0.2)
    assert len(reg.stops) == 2
    checks = reg.checks
    text, outcome = await jobs.wait("t9", j, 0.1)
    assert outcome == "pending" and reg.checks > checks + 1 and len(reg.stops) == 2
    reg.alive = False
    text, outcome = await jobs.wait("t9", j, 5)
    assert "结束了，退出码 1" in text and jobs._status("t9", j) == ("done", 1)


async def test_job_status_rechecks_unconfirmed_group(conn, home, fast_stop):
    from megent.tools.service_tools import ServiceTools

    reg = FakeProcRegistry(alive=True, stop_returns=False)
    jobs, j = await _bash_job(conn, home, ExecResult(exit_code=EXIT_TIMEOUT, stdout=b"", stderr=b"timeout"), reg)
    await jobs.wait("t9", j, 0.3)
    assert jobs._status("t9", j)[0] == "running"
    reg.alive = False
    service = ServiceTools(recall=None)
    jobs.register(service)
    out = await service.invoke(SimpleNamespace(task_id="t9", generation=1), None, "JobStatus", {"job_id": j}, 2)
    assert out.outcome == "error" and "结束了，退出码 1" in out.text and out.exit_code == 1


async def test_stop_succeeds_on_timed_out_job(conn, home, fast_stop):
    reg = FakeProcRegistry(alive=True, stop_returns=False)
    jobs, j = await _bash_job(conn, home, ExecResult(exit_code=EXIT_TIMEOUT, stdout=b"", stderr=b"timeout"), reg)
    await jobs.wait("t9", j, 0.3)
    reg.stop_returns = True
    text, outcome = await jobs.stop("t9", j)
    assert text == f"{j} 已停掉。" and jobs._status("t9", j)[0] == "stopped"


async def test_run_end_cancels_in_flight_confirmation(conn, home, fast_stop):
    reg = FakeProcRegistry(alive=True, hang_stop=True)
    jobs, j = await _bash_job(conn, home, ExecResult(exit_code=EXIT_TIMEOUT, stdout=b"", stderr=b"timeout"), reg, task_id="t11")
    for _ in range(100):
        if reg.stops:
            break
        await asyncio.sleep(0.01)
    confirm = jobs._confirming[("t11", j)]
    assert reg.stops == [("t11", "c1")] and not confirm.done()
    assert jobs.stop_all_for("t11") == 1
    await asyncio.sleep(0)
    assert confirm.cancelled() and jobs._confirming == {} and jobs._status("t11", j)[0] == "lost"
