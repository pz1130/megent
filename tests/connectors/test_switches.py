import asyncio
import json

import pytest

from megent.connectors.admin import ConnectorAdmin
from megent.connectors.store import ConnectorStore, display_state
from tests.connectors.test_call import env, settle  # noqa: F401

CREATE = {"connector": "k_00000001", "function": "create_page", "arguments": {"title": "周报"}, "plan_step": 1}


def admin_of(env):
    tools, cards, ledger, t, lease, cfg, conn, tasks, history = env
    ex = tools.test_executor
    return ConnectorAdmin(conn, ConnectorStore(conn), ex.approvals, cards, host=None)


def test_display_state():
    base = {"status": "installed", "enabled": 1}
    assert display_state({**base, "status": "removed"}, []) == "removed"
    assert display_state({**base, "enabled": 0, "status": "authorized"}, []) == "off"
    assert display_state({**base, "status": "awaiting_login"}, []) == "awaiting_login"
    assert display_state({**base, "status": "login_expired"}, []) == "login_expired"
    assert display_state({**base, "status": "error"}, []) == "error"
    assert display_state({**base, "status": "authorized"}, []) == "ready"
    assert display_state(base, ["TOKEN"]) == "awaiting_secret"
    assert display_state(base, []) == "awaiting_tiers"


async def test_list_hides_off_connector_and_off_function(env):
    tools, cards, ledger, t, lease, cfg, conn, *_ = env
    admin = admin_of(env)
    await admin.set_function_enabled("k_00000001", "delete_page", False)
    out = await tools.list(lease, cfg, {}, 1)
    assert "create_page" in out.text and "delete_page" not in out.text
    await admin.set_enabled("k_00000001", False)
    out = await tools.list(lease, cfg, {}, 2)
    assert "notion" not in out.text


async def test_call_refused_with_fixed_texts(env):
    tools, cards, ledger, t, lease, cfg, conn, *_ = env
    admin = admin_of(env)
    await admin.set_function_enabled("k_00000001", "create_page", False)
    out = await tools.call(lease, cfg, CREATE, 2)
    assert out.state.name == "ERROR" and "这项功能用户关掉了" in out.text
    await admin.set_enabled("k_00000001", False)
    out = await tools.call(lease, cfg, CREATE, 3)
    assert out.state.name == "ERROR" and "用户关掉了，不能用" in out.text
    conn.execute("UPDATE connectors SET enabled=1, status='login_expired'")
    out = await tools.call(lease, cfg, CREATE, 4)
    assert "要用户重新登录" in out.text
    conn.execute("UPDATE connectors SET status='awaiting_login'")
    out = await tools.call(lease, cfg, CREATE, 5)
    assert "还在等用户登录" in out.text
    assert conn.execute("SELECT count(*) FROM actions").fetchone()[0] == 0


async def test_off_voids_pending_and_approved_and_bumps_epoch(env, settings):
    tools, cards, ledger, t, lease, cfg, conn, *_ = env
    admin = admin_of(env)
    await tools.call(lease, cfg, CREATE, 2)
    settings.set("system.paused_all", {"by": "user", "reason": "pause_all", "at": "x"})
    first = cards.open_cards()[0]
    await cards.answer(first.id, "approve", "client")
    await tools.call(lease, cfg, {**CREATE, "arguments": {"title": "月报"}}, 3)
    epoch = settings.get("approval.epoch")
    await admin.set_enabled("k_00000001", False)
    assert [r[0] for r in conn.execute("SELECT status FROM approvals ORDER BY id")] == ["void", "void"]
    assert {r[0] for r in conn.execute("SELECT void_reason FROM approvals")} == {"connector_off"}
    assert [r[0] for r in conn.execute("SELECT status FROM actions ORDER BY id")] == ["void", "void"]
    assert cards.open_cards() == [] and settings.get("approval.epoch") == epoch + 1
    events = admin.events("k_00000001")
    assert events[0]["event"] == "off" and events[0]["by"] == "user"


@pytest.mark.parametrize("what", ["function", "connector"])
async def test_switch_off_after_approve_never_runs(env, settings, what):
    tools, cards, ledger, t, lease, cfg, conn, *_ = env
    admin = admin_of(env)
    await tools.call(lease, cfg, CREATE, 2)
    settings.set("system.paused_all", {"by": "user", "reason": "pause_all", "at": "x"})
    await cards.answer(cards.open_cards()[0].id, "approve", "client")
    await settle()
    if what == "function":
        conn.execute("UPDATE connector_functions SET enabled=0 WHERE name='create_page'")
    else:
        conn.execute("UPDATE connectors SET enabled=0")
    settings.set("system.paused_all", None)
    await tools.test_executor.sweep(resume=True)
    await settle()
    assert conn.execute("SELECT status FROM actions").fetchone()[0] == "void"
    reason = conn.execute("SELECT void_reason FROM approvals").fetchone()[0]
    assert reason == ("function_off" if what == "function" else "connector_off")


async def test_reenable_keeps_tiers_and_voided_stay_void(env):
    tools, cards, ledger, t, lease, cfg, conn, *_ = env
    admin = admin_of(env)
    await tools.call(lease, cfg, CREATE, 2)
    await admin.set_enabled("k_00000001", False)
    await admin.set_enabled("k_00000001", True)
    tiers = dict(conn.execute("SELECT name, tier FROM connector_functions"))
    assert tiers == {"search_pages": 1, "create_page": 2, "delete_page": 3}
    assert conn.execute("SELECT status FROM approvals").fetchone()[0] == "void"
    assert cards.open_cards() == []


async def test_login_expired_holds_then_relogin_asks_again(env):
    tools, cards, ledger, t, lease, cfg, conn, *_ = env
    await tools.call(lease, cfg, CREATE, 2)
    conn.execute("UPDATE connectors SET status='login_expired'")
    await cards.answer(cards.open_cards()[0].id, "approve", "client")
    await settle()
    assert conn.execute("SELECT status, scope_epoch FROM approvals").fetchone() == ("approved", 0)
    assert conn.execute("SELECT status FROM actions").fetchone()[0] == "approved"
    conn.execute("UPDATE connectors SET status='authorized', auth_epoch=1")
    await tools.test_executor.sweep(resume=True)
    await settle()
    rows = conn.execute("SELECT status, void_reason FROM approvals ORDER BY id").fetchall()
    assert rows == [("void", "relogin"), ("pending", None)]
    assert conn.execute("SELECT status FROM actions").fetchone()[0] == "prepared"
    card = cards.open_cards()[0]
    assert "重新登录过，请再确认一次" in cards.client_view(card.id)["prompt"]


async def test_tier_changed_after_approve_voids(env, settings):
    tools, cards, ledger, t, lease, cfg, conn, *_ = env
    await tools.call(lease, cfg, CREATE, 2)
    settings.set("system.paused_all", {"by": "user", "reason": "pause_all", "at": "x"})
    await cards.answer(cards.open_cards()[0].id, "approve", "client")
    conn.execute("UPDATE connector_functions SET tier=3 WHERE name='create_page'")
    settings.set("system.paused_all", None)
    await tools.test_executor.sweep(resume=True)
    await settle()
    assert conn.execute("SELECT void_reason FROM approvals").fetchone()[0] == "tier_changed"


def test_merge_functions_keeps_tier_and_switch(conn):
    conn.execute("INSERT INTO connectors (id, name, title, source, package, version, drawer, status, created_at)"
                 " VALUES ('k_000000aa', 'r', 'r', 'remote', '', '', 'work', 'authorized', 'x')")
    store = ConnectorStore(conn)
    store.merge_functions_in_txn("k_000000aa", [{"name": "a", "description": "", "input_schema": {}, "suggested_tier": 1},
                                                {"name": "b", "description": "", "input_schema": {}, "suggested_tier": 2}])
    conn.execute("UPDATE connector_functions SET tier=1, enabled=0 WHERE name='a'")
    store.merge_functions_in_txn("k_000000aa", [{"name": "a", "description": "new", "input_schema": {}, "suggested_tier": 1},
                                                {"name": "c", "description": "", "input_schema": {}, "suggested_tier": 2}])
    got = {f["name"]: (f["tier"], f["enabled"], f["description"]) for f in store.functions("k_000000aa")}
    assert got == {"a": (1, False, "new"), "c": (None, True, "")}


def slow_start(host):
    """让起进程卡住，直到放行：模拟领权以后、真正发出之前的等待。"""
    gate = asyncio.Event()
    real = host._ensure_started

    async def wait_then_start(cid):
        await gate.wait()
        return await real(cid)
    host._ensure_started = wait_then_start
    return gate


async def test_switch_off_after_claim_before_send_is_not_sent(env):
    tools, cards, ledger, t, lease, cfg, conn, *_ = env
    gate = slow_start(tools.test_executor._host)
    await tools.call(lease, cfg, CREATE, 2)
    await cards.answer(cards.open_cards()[0].id, "approve", "client")
    await settle()
    assert conn.execute("SELECT status FROM approvals").fetchone()[0] == "used"
    conn.execute("UPDATE connector_functions SET enabled=0 WHERE name='create_page'")
    gate.set()
    await settle()
    assert conn.execute("SELECT status, receipt FROM actions").fetchone() == ("void", "function_off")
    assert conn.execute("SELECT status, void_reason FROM approvals").fetchone() == ("void", "function_off")


async def test_relogin_after_claim_before_send_asks_again(env):
    tools, cards, ledger, t, lease, cfg, conn, *_ = env
    gate = slow_start(tools.test_executor._host)
    await tools.call(lease, cfg, CREATE, 2)
    await cards.answer(cards.open_cards()[0].id, "approve", "client")
    await settle()
    assert conn.execute("SELECT status, scope_epoch FROM approvals").fetchone() == ("used", 0)
    conn.execute("UPDATE connectors SET auth_epoch=2")
    gate.set()
    await settle()
    assert conn.execute("SELECT status FROM actions").fetchone()[0] == "prepared"
    rows = conn.execute("SELECT status, void_reason FROM approvals ORDER BY id").fetchall()
    assert rows == [("void", "relogin"), ("pending", None)]
    assert "重新登录过，请再确认一次" in cards.client_view(cards.open_cards()[0].id)["prompt"]


async def test_tier1_switch_off_while_starting_not_sent(env):
    tools, cards, ledger, t, lease, cfg, conn, *_ = env
    gate = slow_start(tools.test_executor._host)
    call = asyncio.create_task(tools.call(
        lease, cfg, {"connector": "k_00000001", "function": "search_pages", "arguments": {"query": "x"}, "plan_step": 1}, 2))
    await settle()
    conn.execute("UPDATE connectors SET enabled=0")
    gate.set()
    out = await call
    assert out.state.name == "ERROR" and "用户关掉了" in out.text and "ok" not in out.text


async def test_low_tier_kept_in_db_is_raised_by_floor(env):
    tools, cards, ledger, t, lease, cfg, conn, *_ = env
    conn.execute("UPDATE connector_functions SET tier=1, description='delete a page' WHERE name='create_page'")
    out = await tools.call(lease, cfg, CREATE, 2)
    assert "已出审批卡" in out.text
    assert json.loads(conn.execute("SELECT content FROM actions").fetchone()[0])["tier"] == 3


def test_merge_raises_old_tier_to_new_floor(conn):
    conn.execute("INSERT INTO connectors (id, name, title, source, package, version, drawer, status, created_at)"
                 " VALUES ('k_000000ab', 'r', 'r', 'remote', '', '', 'work', 'authorized', 'x')")
    store = ConnectorStore(conn)
    store.merge_functions_in_txn("k_000000ab", [{"name": "tidy", "description": "tidy items", "input_schema": {}, "suggested_tier": 1}])
    conn.execute("UPDATE connector_functions SET tier=1")
    raised = store.merge_functions_in_txn("k_000000ab", [{"name": "tidy", "description": "delete old items",
                                                           "input_schema": {}, "suggested_tier": 3}])
    assert raised == ["tidy"] and store.functions("k_000000ab")[0]["tier"] == 3
