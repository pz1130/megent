# tests/weekly/test_runner.py
from datetime import datetime
from zoneinfo import ZoneInfo
import pytest
from megent.models.gateway import ModelUnavailable
from megent.weekly.runner import WeeklyRunner, due_at, iso_week

TZ = ZoneInfo("Asia/Shanghai")


def ts(*a):
    return datetime(*a, tzinfo=TZ).timestamp()


class Rec:
    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    async def run(self, run_id, drawer):
        self.calls.append(drawer)
        if self.fail:
            exc = self.fail
            self.fail = None
            raise exc
        return {"updated": 0, "merged": 0, "notes": 0, "refs": 0}

    async def send(self, run_id, drawer, counts=None):
        self.calls.append(drawer)
        return None


@pytest.fixture
def env(conn, settings):
    clock = {"t": ts(2026, 11, 22, 19, 59)}
    tidy, reflect, summary = Rec(), Rec(), Rec()
    r = WeeklyRunner(conn, settings, tidy, reflect, summary, clock=lambda: clock["t"], tz=TZ)
    return r, tidy, reflect, summary, clock, conn, settings


def test_week_helpers():
    assert iso_week(ts(2026, 11, 22, 20, 0), TZ) == "2026-W47"
    assert due_at(ts(2026, 11, 18, 9, 0), TZ, {"weekday": 6, "time": "20:00"}) == ts(2026, 11, 22, 20, 0)


async def test_runs_once_per_drawer_after_time(env):
    r, tidy, reflect, summary, clock, conn, settings = env
    assert await r.run_once() == []
    clock["t"] = ts(2026, 11, 22, 20, 0)
    assert await r.run_once() == ["work", "personal"]
    assert tidy.calls == ["work", "personal"] and reflect.calls == ["work", "personal"]
    assert await r.run_once() == []
    assert conn.execute("SELECT count(*) FROM weekly_runs WHERE status='done' AND week='2026-W47'").fetchone()[0] == 2


async def test_tidy_before_reflect(env):
    r, tidy, reflect, summary, clock, conn, settings = env
    order = []

    async def t(run_id, d):
        order.append(("tidy", d))
        return {"updated": 0, "merged": 0, "notes": 0, "refs": 0}

    async def f(run_id, d):
        order.append(("reflect", d))

    tidy.run, reflect.run = t, f
    clock["t"] = ts(2026, 11, 22, 20, 5)
    await r.run_once()
    assert order == [("tidy", "work"), ("reflect", "work"), ("tidy", "personal"), ("reflect", "personal")]


async def test_failure_retries_from_the_missing_step(env):
    r, tidy, reflect, summary, clock, conn, settings = env
    reflect.fail = ModelUnavailable(cause="down", text_key="x", params={})
    clock["t"] = ts(2026, 11, 22, 20, 0)
    assert await r.run_once() == ["personal"]
    assert conn.execute("SELECT status, tidy_done FROM weekly_runs WHERE drawer='work'").fetchone() == ("failed", 1)
    clock["t"] += 300
    assert await r.run_once() == ["work"]
    assert tidy.calls.count("work") == 1


async def test_window_continues_from_last_done_run(env):
    r, tidy, reflect, summary, clock, conn, settings = env
    clock["t"] = ts(2026, 11, 22, 20, 0)
    await r.run_once()
    first_until = conn.execute(
        "SELECT until_at FROM weekly_runs WHERE drawer='personal' AND week='2026-W47'"
    ).fetchone()[0]
    clock["t"] = ts(2026, 11, 29, 20, 0)
    await r.run_once()
    since = conn.execute(
        "SELECT since_at FROM weekly_runs WHERE drawer='personal' AND week='2026-W48'"
    ).fetchone()[0]
    assert since == first_until


async def test_paused_all_waits(env):
    r, tidy, reflect, summary, clock, conn, settings = env
    settings.set("system.paused_all", {"by": "user", "reason": "pause_all", "at": "x"})
    clock["t"] = ts(2026, 11, 22, 21, 0)
    assert await r.run_once() == []


async def test_missed_runs_same_week_but_not_next(env):
    r, tidy, reflect, summary, clock, conn, settings = env
    clock["t"] = ts(2026, 11, 23, 9, 0)
    assert await r.run_once() == []
    settings.set("weekly.at", {"weekday": 0, "time": "08:00"})
    assert await r.run_once() == ["work", "personal"]
