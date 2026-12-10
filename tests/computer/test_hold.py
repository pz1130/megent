# tests/computer/test_hold.py
import asyncio


async def test_acquire_sets_token_clears_pasteboard_and_keeps_awake(hold_env):
    hold, api, clock, task = hold_env
    t1 = task("a")
    assert await hold.acquire(t1, "work") == ""
    assert api.token == hold.token(t1) and api.pasteboard_cleared == 1 and api.awake


async def test_second_task_is_busy_until_release(hold_env):
    hold, api, clock, task = hold_env
    t1, t2 = task("a"), task("b")
    await hold.acquire(t1, "work")
    assert await hold.acquire(t2, "work") == "computer.busy"
    assert await hold.release(t1)
    assert api.token is None and api.pasteboard_cleared == 2 and not api.awake
    assert await hold.acquire(t2, "work") == ""


async def test_disabled_and_helper_down(hold_env, settings):
    hold, api, clock, task = hold_env
    t1 = task("a")
    settings.set("computer.enabled", False)
    assert await hold.acquire(t1, "work") == "computer.disabled"
    settings.set("computer.enabled", True)
    api.down = True
    assert await hold.acquire(t1, "work") == "computer.helper_down"


async def test_takeover_revokes_and_handback_issues_new_token(hold_env):
    hold, api, clock, task = hold_env
    t1 = task("a")
    await hold.acquire(t1, "work")
    old = hold.token(t1)
    assert await hold.enter_takeover(t1)
    assert api.token is None and hold.token(t1) is None and hold.row().state == "takeover"
    assert await hold.acquire(task("b"), "work") == "computer.in_takeover"
    new = await hold.begin_handback(t1)
    assert new and new != old and api.token == new and api.pasteboard_cleared == 2
    assert await hold.finish_handback(t1) and hold.row().state == "held"


async def test_helper_restart_resyncs_token(hold_env):
    hold, api, clock, task = hold_env
    t1 = task("a")
    await hold.acquire(t1, "work")
    tok = hold.token(t1)
    await hold.resync(await api.ping())  # 第一次见到这个实例：记下
    api.token = None
    api.instance = "new"  # 助手被 launchd 重启：令牌丢了
    await hold.resync(await api.ping())
    assert api.token == tok and api.awake
    await api.click(tok, 1, 1)  # 不再是 stale_token


async def test_concurrent_acquire_one_winner_token_matches_db(hold_env, conn):
    hold, api, clock, task = hold_env
    t1, t2 = task("a"), task("b")
    orig = api.set_token

    async def slow_set(tok):
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await orig(tok)

    api.set_token = slow_set
    r = await asyncio.gather(hold.acquire(t1, "work"), hold.acquire(t2, "work"))
    assert sorted(r) == ["", "computer.busy"]
    winner = t1 if r[0] == "" else t2
    row = conn.execute("SELECT task_id, token FROM computer_hold WHERE id=1").fetchone()
    assert row[0] == winner and row[1] == api.token == hold.token(winner)


async def test_handback_states(hold_env):
    hold, api, clock, task = hold_env
    t1 = task("a")
    await hold.acquire(t1, "work")
    await hold.enter_takeover(t1)
    tok = await hold.begin_handback(t1)
    assert hold.row().state == "handing_back" and hold.token(t1) == tok == api.token
    assert await hold.abort_handback(t1)
    assert hold.row().state == "takeover" and api.token is None
    await hold.begin_handback(t1)
    assert await hold.finish_handback(t1) and hold.row().state == "held"


async def test_holder_at_and_ambiguous_window(hold_env):
    hold, api, clock, task = hold_env
    t1, t2 = task("a"), task("b")
    await hold.acquire(t1, "work")
    clock["t"] += 100
    await hold.release(t1)
    clock["t"] += 1
    await hold.acquire(t2, "work")
    base = clock["t"]
    assert hold.holder_at("work", base - 50) == (t1, False)
    assert hold.holder_at("work", base + 5)[1] is True  # 刚换手：归属不明
    assert hold.holder_at("work", base + 40) == (t2, False)


async def test_idle_release_but_not_while_card_pending_or_in_takeover(hold_env, conn):
    hold, api, clock, task = hold_env
    t1 = task("a")
    await hold.acquire(t1, "work")
    clock["t"] += 11 * 60
    conn.execute(
        "INSERT INTO actions (task_id, generation, kind, account, target, idem_key, status, created_at, updated_at) "
        "VALUES (?, 1, 'computer_act', 'work', '{}', 'k1', 'prepared', 'x', 'x')",
        (t1,),
    )
    aid = conn.execute("SELECT max(id) FROM actions").fetchone()[0]
    conn.execute(
        "INSERT INTO approvals (action_id, card_id, status, binding_sha256, epoch, created_at) "
        "VALUES (?, 'c1', 'pending', 'b', 0, 'x')",
        (aid,),
    )
    assert await hold.reap() == []
    conn.execute("UPDATE approvals SET status='void'")
    assert await hold.reap() == [(t1, "idle_released")]


async def test_takeover_expires_after_a_day(hold_env):
    hold, api, clock, task = hold_env
    t1 = task("a")
    await hold.acquire(t1, "work")
    await hold.enter_takeover(t1)
    clock["t"] += 23 * 3600
    assert await hold.reap() == []
    clock["t"] += 2 * 3600
    assert await hold.reap() == [(t1, "takeover_expired")] and hold.row().state == "free"


def test_refusals(hold_env):
    hold, api, clock, task = hold_env
    t1 = task("a")
    assert not hold.note_refusal(t1, severe=False) and not hold.note_refusal(t1, severe=False)
    assert hold.note_refusal(t1, severe=False)
    hold.note_success(t1)
    assert hold.note_refusal(t1, severe=True)


async def test_lazy_handshake_and_failed_renewal(hold_env, settings):
    hold, api, _, make_task = hold_env
    tid = make_task("a")
    ping = api.ping

    async def first_ping():
        info = await ping()
        await hold.resync(info)
        return info

    api.ping = first_ping
    assert await asyncio.wait_for(hold.acquire(tid, "work"), timeout=0.5) == ""

    class LostPermission:
        async def quick(self):
            return ["accessibility"]

    hold.check = LostPermission()
    assert await hold.acquire(tid, "work") == "computer.disabled"
    assert not settings.get("computer.enabled")
    assert api.token is None and hold.row().state == "free"


async def test_disabled_startup_drops_persisted_token(hold_env, settings):
    hold, api, _, make_task = hold_env
    tid = make_task("a")
    assert await hold.acquire(tid, "work") == ""
    settings.set("computer.enabled", False)
    api.token = None
    await hold.startup()
    assert hold.row().state == "free" and api.token is None


async def test_every_change_of_holder_is_announced_once(hold_env):
    hold, api, clock, task = hold_env
    seen = []

    async def on_change():
        seen.append(hold.row().state)
    hold.on_change = on_change
    t1 = task("a")
    await hold.acquire(t1, "work")
    await hold.acquire(t1, "work")          # same holder again: no news
    assert await hold.enter_takeover(t1)
    assert await hold.begin_handback(t1)
    assert await hold.finish_handback(t1)
    assert await hold.release(t1)
    assert seen == ["held", "takeover", "handing_back", "held", "free"]


async def test_a_failing_listener_does_not_break_the_hold(hold_env):
    hold, api, clock, task = hold_env

    async def boom():
        raise RuntimeError("client gone")
    hold.on_change = boom
    t1 = task("a")
    assert await hold.acquire(t1, "work") == ""
    assert hold.row().state == "held"
