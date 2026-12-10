import asyncio
import logging
import subprocess
import sys

from megent.cli import watchdog_once
from megent.control.service import InstanceLock
from megent.hostrun.procs import MARKER_ENV, ProcRegistry


def _spawn_sleep(marker: str):
    return subprocess.Popen(
        [sys.executable, "-I", "-c", "import time; time.sleep(60)"],
        env={"PATH": "/usr/bin:/bin", MARKER_ENV: marker},
        start_new_session=True,
    )


async def test_cleans_leftover_proc_when_control_absent(home):
    reg = ProcRegistry(home, "boot-old")
    p = _spawn_sleep(reg.marker("t1", 1))
    reg.note_root("t1", p.pid)
    await asyncio.sleep(0.2)
    try:
        assert await watchdog_once(home) >= 1
        assert p.wait(timeout=5) is not None
    finally:
        if p.poll() is None:
            p.kill()
            p.wait(timeout=5)


async def test_noop_when_control_running(home):
    reg = ProcRegistry(home, "boot-old")
    p = _spawn_sleep(reg.marker("t1", 1))
    reg.note_root("t1", p.pid)
    lock = InstanceLock(home.lock_file)
    lock.acquire()
    try:
        assert await watchdog_once(home) == 0
        assert p.poll() is None
    finally:
        lock.release()
        p.kill()
        p.wait(timeout=5)


async def test_service_cannot_start_while_watchdog_cleans(home, monkeypatch, caplog):
    seen = {}
    orig_stop = ProcRegistry.stop

    async def slow_stop(self, *args, **kwargs):
        seen["service_got_lock"] = InstanceLock(home.lock_file).acquire()
        return await orig_stop(self, *args, **kwargs)

    reg = ProcRegistry(home, "boot-old")
    p = _spawn_sleep(reg.marker("t1", 1))
    reg.note_root("t1", p.pid)
    monkeypatch.setattr(ProcRegistry, "stop", slow_stop)
    with caplog.at_level(logging.INFO, logger="megent.watchdog"):
        try:
            assert await watchdog_once(home) >= 1
        finally:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=5)
    assert seen["service_got_lock"] is False
    assert InstanceLock.is_held(home.lock_file) is False


def test_watchdog_command_exits_zero_and_logs_to_its_own_file(home, monkeypatch):
    from megent import cli

    async def boom(paths):
        del paths
        raise RuntimeError("x")

    monkeypatch.setattr(cli, "watchdog_once", boom)
    assert cli.main(["watchdog"]) == 0
    assert (home.logs / "watchdog.log").exists()
