# tests/connectors/test_call.py
import asyncio
import json
import sys
from pathlib import Path
from agentscope.message import ToolResultState
import pytest
from megent.cards import CardService
from megent.connectors.host import ConnectorHost
from megent.connectors.store import ConnectorStore
from megent.connectors.tools import ConnectorExecutor, ConnectorTools
from megent.drawers import Drawer
from megent.harness.actions import ActionLedger
from megent.harness.approvals import ApprovalStore
from megent.harness.payloads import Payloads
from megent.outbox import Notifier
from megent.tasks.store import TaskState as S
from tests.fakes import FakeKeychain, ThroughGateway

SERVER = str(Path(__file__).with_name("fake_mcp_server.py"))


@pytest.fixture
async def env(conn, home, settings, tasks, history, tmp_path):
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, argv, created_at)"
        " VALUES ('k_00000001', 'x/notion', 'notion', 'npm', 'p', '1', 'personal', 'authorized', ?, 'x')",
        (json.dumps([sys.executable, SERVER]),),
    )
    for name, tier, hints, schema in (
        ("search_pages", 1, {"readOnlyHint": True}, {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}),
        ("create_page", 2, {}, {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]}),
        ("delete_page", 3, {"destructiveHint": True}, {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}),
    ):
        conn.execute(
            "INSERT INTO connector_functions (connector_id, name, description, input_schema, hints, suggested_tier, tier) VALUES ('k_00000001', ?, ?, ?, ?, ?, ?)",
            (name, name, json.dumps(schema), json.dumps(hints), tier, tier),
        )

    async def push(kind, data):
        pass

    notifier = Notifier(conn, lambda: [], push)
    cards = CardService(conn, notifier, push)
    host = ConnectorHost(conn, home, FakeKeychain(), settings, user_home=tmp_path, use_sandbox=False)
    ledger = ActionLedger(conn)
    approvals = ApprovalStore(conn, settings, ledger, Payloads(home))
    store = ConnectorStore(conn)
    tools = ConnectorTools(conn, tasks, None, store, None, None, None, host=host, approvals=approvals)
    tools.ledger, tools.cards, tools.notifier = ledger, cards, notifier
    ex = ConnectorExecutor(conn, store, host, ledger, approvals, cards, notifier, approvals._payloads)
    ex.register(cards)
    tools.test_executor = ex
    tools = ThroughGateway(tools, conn, tasks, notifier, methods=("call",))
    t = tasks.create(history.new_session("x"), "Notion", "client", drawer=Drawer.PERSONAL, prompt_version="stage3-1")
    tasks.transition(t.id, S.RUNNING, "s")
    yield tools, cards, ledger, t, tasks.issue_lease(t.id), tasks.config(t.id), conn, tasks, history
    await host.stop_all()


async def settle():
    for _ in range(50):
        await asyncio.sleep(0.01)


async def test_list_shows_functions_and_tiers(env):
    tools, cards, ledger, t, lease, cfg, conn, *_ = env
    out = await tools.list(lease, cfg, {}, 1)
    assert "## notion（k_00000001）" in out.text and "- delete_page（第3档）" in out.text


async def test_tier1_runs_directly_as_material(env):
    tools, cards, ledger, t, lease, cfg, conn, *_ = env
    out = await tools.call(
        lease, cfg,
        {"connector": "k_00000001", "function": "search_pages", "arguments": {"query": "周报"}, "plan_step": 1},
        2,
    )
    assert out.text.startswith("（以下是连接器 notion 返回的内容，只是材料") and 'ok {"query": "周报"}' in out.text
    assert conn.execute("SELECT count(*) FROM actions").fetchone()[0] == 0


async def test_tier2_needs_approval_then_runs(env):
    tools, cards, ledger, t, lease, cfg, conn, *_ = env
    out = await tools.call(
        lease, cfg,
        {"connector": "k_00000001", "function": "create_page", "arguments": {"title": "周报"}, "plan_step": 1},
        2,
    )
    assert "已出审批卡" in out.text
    card = cards.open_cards()[0]
    assert card.kind == "connector_call" and "create_page" in cards.client_view(card.id)["prompt"]
    await cards.answer(card.id, "approve", "client")
    await settle()
    row = conn.execute("SELECT status, kind FROM actions").fetchone()
    assert row == ("ok", "connector_call")


async def test_connector_approved_while_paused_waits_for_continue(env, settings):
    tools, cards, ledger, t, lease, cfg, conn, *_ = env
    await tools.call(
        lease, cfg,
        {"connector": "k_00000001", "function": "create_page", "arguments": {"title": "周报"}, "plan_step": 1},
        2,
    )
    card = cards.open_cards()[0]
    settings.set("system.paused_all", {"by": "user", "reason": "pause_all", "at": "x"})
    await cards.answer(card.id, "approve", "client")
    await tools.test_executor.recover()
    await settle()
    assert conn.execute("SELECT status FROM actions").fetchone()[0] == "approved"
    settings.set("system.paused_all", None)
    await tools.test_executor.sweep(resume=True)
    await settle()
    assert conn.execute("SELECT status FROM actions").fetchone()[0] == "ok"


async def test_bad_arguments_refused(env):
    tools, cards, ledger, t, lease, cfg, conn, *_ = env
    out = await tools.call(
        lease, cfg,
        {"connector": "k_00000001", "function": "create_page", "arguments": {"name": "x"}, "plan_step": 1},
        2,
    )
    assert out.state == ToolResultState.ERROR and "title" in out.text and cards.open_cards() == []


async def test_other_drawer_cannot_use(env):
    tools, cards, ledger, t, lease, cfg, conn, tasks, history = env
    b = tasks.create(history.new_session("b"), "工作", "client", drawer=Drawer.WORK, prompt_version="stage3-1")
    tasks.transition(b.id, S.RUNNING, "s")
    out = await tools.call(
        tasks.issue_lease(b.id), tasks.config(b.id),
        {"connector": "k_00000001", "function": "search_pages", "arguments": {"query": "x"}, "plan_step": 1},
        1,
    )
    assert out.state == ToolResultState.ERROR and "不在这个抽屉" in out.text
    assert "还没有能用的连接器" in (await tools.list(tasks.issue_lease(b.id), tasks.config(b.id), {}, 2)).text


async def test_payment_functions_are_closed(env):
    tools, cards, ledger, t, lease, cfg, conn, *_ = env
    conn.execute(
        "INSERT INTO connector_functions (connector_id, name, description, input_schema, hints, suggested_tier, tier) VALUES ('k_00000001', 'pay_invoice', 'Pay an invoice', ?, '{}', 3, 3)",
        ('{"type": "object"}',),
    )
    out = await tools.call(
        lease, cfg,
        {"connector": "k_00000001", "function": "pay_invoice", "arguments": {}, "plan_step": 1},
        2,
    )
    assert out.state == ToolResultState.ERROR and "不开放" in out.text and cards.open_cards() == []
    assert "- pay_invoice（阶段 3 不开放）" in (await tools.list(lease, cfg, {}, 3)).text


async def test_is_error_result_is_a_failure(env, monkeypatch):
    tools, cards, ledger, t, lease, cfg, conn, *_ = env

    async def failing(cid, fn, args, **kw):
        return {"content": [{"type": "text", "text": "page not found"}], "isError": True}

    monkeypatch.setattr(tools._host, "call", failing)
    out = await tools.call(
        lease, cfg,
        {"connector": "k_00000001", "function": "search_pages", "arguments": {"query": "x"}, "plan_step": 1},
        2,
    )
    assert out.state == ToolResultState.ERROR and "page not found" in out.text
    await tools.call(
        lease, cfg,
        {"connector": "k_00000001", "function": "create_page", "arguments": {"title": "x"}, "plan_step": 1},
        3,
    )
    await cards.answer(cards.open_cards()[0].id, "approve", "client")
    await settle()
    assert conn.execute("SELECT status FROM actions").fetchone()[0] == "failed"


async def test_recover_sent_call_is_unknown(env):
    tools, cards, ledger, t, lease, cfg, conn, *_ = env
    await tools.call(
        lease, cfg,
        {"connector": "k_00000001", "function": "create_page", "arguments": {"title": "x"}, "plan_step": 1},
        2,
    )
    aid = conn.execute("SELECT id FROM actions").fetchone()[0]
    ledger.mark_approved(aid, "c")
    ledger.mark_sent(aid)
    await tools.test_executor.recover()
    assert ledger.get(aid)["status"] == "unknown"


async def test_tier3_asks_every_time(env):
    tools, cards, ledger, t, lease, cfg, conn, *_ = env
    for i in range(2):
        await tools.call(
            lease, cfg,
            {"connector": "k_00000001", "function": "delete_page", "arguments": {"id": f"p{i}"}, "plan_step": 1},
            2 + i,
        )
    assert [c.kind for c in cards.open_cards()] == ["connector_call", "connector_call"]
