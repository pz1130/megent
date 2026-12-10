import asyncio
import os
import subprocess
import sys
import textwrap
import psutil
from megent.hostrun.procs import MARKER_ENV, ProcId, ProcRegistry


def spawn(code, env_extra=None):
    env = {"PATH": "/usr/bin:/bin", **(env_extra or {})}
    return subprocess.Popen([sys.executable, "-I", "-c", textwrap.dedent(code)], env=env, start_new_session=True)


ESCAPE = """
import os, time
pid = os.fork()
if pid == 0:
    os.setsid()
    os.execve("/bin/sleep", ["sleep", "60"], {})
time.sleep(1.5)
"""


async def test_escaped_session_is_found_by_registry(home):
    reg = ProcRegistry(home, "boot1", scan_every_s=0.2)
    p = spawn(ESCAPE, {MARKER_ENV: reg.marker("t1", 1)})
    root = reg.note_root("t1", p.pid)
    watcher = asyncio.create_task(reg.watch("t1", root))
    await asyncio.sleep(2.0)
    assert p.poll() is not None
    found = reg.find(task_id="t1")
    assert len(found) == 1
    (escaped,) = found
    assert await reg.stop(task_id="t1") is True
    assert not psutil.pid_exists(escaped.pid) or psutil.Process(escaped.pid).create_time() != escaped.started
    watcher.cancel()
    await watcher


async def test_marker_finds_children_without_registry(home):
    reg = ProcRegistry(home, "boot1")
    p = spawn(
        "import subprocess,time; subprocess.Popen(['/bin/sleep','60']); time.sleep(60)",
        {MARKER_ENV: reg.marker("t1", 1)},
    )
    await asyncio.sleep(0.5)
    assert len(reg.find(task_id="t1")) == 2
    assert await reg.stop(task_id="t1") is True
    assert p.wait(timeout=5) is not None


async def test_other_task_untouched(home):
    reg = ProcRegistry(home, "boot1")
    mine = spawn("import time; time.sleep(60)", {MARKER_ENV: reg.marker("t1", 1)})
    other = spawn("import time; time.sleep(60)", {MARKER_ENV: reg.marker("t2", 1)})
    await asyncio.sleep(0.3)
    try:
        await reg.stop(task_id="t1")
        assert mine.wait(timeout=5) is not None and other.poll() is None
    finally:
        other.kill()
        other.wait(timeout=5)


async def test_pid_reuse_is_not_killed(home):
    reg = ProcRegistry(home, "boot1")
    p = spawn("import time; time.sleep(60)")
    try:
        real = ProcId(p.pid, psutil.Process(p.pid).create_time())
        fake = ProcId(p.pid, real.started - 1000)
        reg._append("t1", fake, pgid=p.pid)
        assert reg.find(task_id="t1") == set()
        await reg.stop(task_id="t1")
        assert p.poll() is None
    finally:
        p.kill()
        p.wait(timeout=5)


async def test_unconfirmed_when_process_cannot_be_read(home, monkeypatch):
    reg = ProcRegistry(home, "boot1")
    p = spawn("import time; time.sleep(60)", {MARKER_ENV: reg.marker("t1", 1)})
    reg.note_root("t1", p.pid)
    real_kill = os.kill
    monkeypatch.setattr(os, "kill", lambda pid, sig: None if pid == p.pid else real_kill(pid, sig))
    try:
        assert await reg.stop(task_id="t1", term_wait_s=0.2) is False
        assert "t1" in reg.unclean() and (home.procs_dir / "t1.jsonl").exists()
    finally:
        monkeypatch.undo()
        p.kill()
        p.wait(timeout=5)


async def test_startup_cleanup_kills_other_instance_before_resume(home):
    old = ProcRegistry(home, "boot-old")
    p = spawn("import time; time.sleep(60)", {MARKER_ENV: old.marker("t1", 3)})
    old.note_root("t1", p.pid)
    new = ProcRegistry(home, "boot-new")
    mine = spawn("import time; time.sleep(60)", {MARKER_ENV: new.marker("t9", 1)})
    await asyncio.sleep(0.3)
    try:
        assert await new.stop(other_boots=True) is True
        assert p.wait(timeout=5) is not None and mine.poll() is None
    finally:
        mine.kill()
        mine.wait(timeout=5)
