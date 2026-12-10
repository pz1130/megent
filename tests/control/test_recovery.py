# tests/control/test_recovery.py
import asyncio
from megent.control.recovery import Recovery

async def test_failed_step_kept_and_retried_others_still_run():
    calls = []
    async def routed():
        calls.append("routed"); return 0
    async def closing():
        calls.append("closing")
        if calls.count("closing") == 1:
            raise RuntimeError("model down")
        return 1
    r = Recovery([("routed", routed), ("closing", closing)], retry_s=0.01)
    await asyncio.wait_for(r.run_forever(), 1)
    assert calls == ["routed", "closing", "routed", "closing"] and r.errors() == {}

async def test_errors_reported_while_failing():
    async def closing():
        raise RuntimeError("model down")
    r = Recovery([("closing", closing)], retry_s=60)
    task = asyncio.create_task(r.run_forever())
    await asyncio.sleep(0.01)
    assert r.errors() == {"closing": "RuntimeError"}
    task.cancel()
