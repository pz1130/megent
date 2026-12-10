import asyncio
import logging
from megent import aio

async def test_spawn_keeps_reference_and_logs_failure(caplog):
    async def boom():
        raise RuntimeError("x")
    async def fine():
        return 1
    caplog.set_level(logging.INFO)
    t1, t2 = aio.spawn(boom(), what="boom"), aio.spawn(fine(), what="fine")
    assert t1 in aio._live and t2 in aio._live
    await asyncio.gather(t1, t2, return_exceptions=True)
    await asyncio.sleep(0)
    assert t1 not in aio._live and t2 not in aio._live
    assert "spawn.failed" in caplog.text and "boom" in caplog.text
