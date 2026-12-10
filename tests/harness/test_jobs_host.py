import asyncio
import sys
from pathlib import Path
import pytest
from megent.harness.jobs import JOB_KEY, Jobs, job_key_for
from megent.hostrun.backend import HostTaskSandbox
from megent.hostrun.procs import ProcRegistry

PY = (Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve())


def test_job_key_is_safe():
    assert job_key_for("call_1") == "call_1"
    assert job_key_for("../../x").startswith("h") and "/" not in job_key_for("../../x")


@pytest.mark.hostsandbox
async def test_stop_job_kills_escaped_children_only_of_that_job(home, settings, tmp_path, conn):
    reg = ProcRegistry(home, "b", scan_every_s=0.2)
    sb = HostTaskSandbox(
        home,
        settings,
        reg,
        "t1",
        1,
        home.task_dirs("t1").work,
        "work",
        user_home=tmp_path,
        extra_read=PY,
    )
    await sb.start()

    async def run(key, cmd):
        token = JOB_KEY.set(key)
        try:
            return await sb.backend.exec_shell(["/bin/sh", "-c", cmd], timeout=30)
        finally:
            JOB_KEY.reset(token)

    escape = f'{sys.executable} -I -c "import os,time; os.setsid() if os.fork()==0 else None; time.sleep(20)"'
    a = asyncio.create_task(run("j_a", escape))
    b = asyncio.create_task(run("j_b", "sleep 20"))
    try:
        await asyncio.sleep(1.0)
        assert len(reg.find(task_id="t1", job="j_a")) >= 2 and len(reg.find(task_id="t1", job="j_b")) >= 1
        assert await reg.stop(task_id="t1", job="j_a") is True
        assert reg.find(task_id="t1", job="j_a") == set() and len(reg.find(task_id="t1", job="j_b")) >= 1
    finally:
        await sb.stop()
        for t in (a, b):
            t.cancel()
        await asyncio.gather(a, b, return_exceptions=True)
