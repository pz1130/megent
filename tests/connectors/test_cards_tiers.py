# tests/connectors/test_cards_tiers.py
import json
import sys
from pathlib import Path
import pytest
from megent.cards import CardService
from megent.connectors.cards import ConnectorCards
from megent.connectors.host import ConnectorHost
from megent.connectors.store import ConnectorStore
from megent.connectors.tiers import floor_tier, suggest_tier
from megent.harness.actions import ActionLedger
from megent.harness.approvals import ApprovalStore
from megent.harness.payloads import Payloads
from megent.outbox import Notifier
from tests.fakes import FakeKeychain

SERVER = str(Path(__file__).with_name("fake_mcp_server.py"))


@pytest.mark.parametrize("name,desc,hints,tier", [
    ("search_pages", "Search", {"readOnlyHint": True}, 1),
    ("create_page", "Create", {}, 2),
    ("delete_page", "Delete a page", {"destructiveHint": True}, 3),
    ("archive", "Move to trash", {"readOnlyHint": True}, 3),
    ("pay_invoice", "Pay", {}, 3),
    ("下单", "", {}, 3),
    ("createPayment", "", {}, 3),
    ("refund_orders", "", {}, 3),
    ("display_page", "Display a page", {"readOnlyHint": True}, 1),
    ("get_payload", "Return the raw payload", {"readOnlyHint": True}, 1),
    ("list_items", "sort_order and border options", {"readOnlyHint": True}, 1),
    ("set_dropdown", "Reorder dropdown entries", {}, 2),
])
def test_suggest_tier(name, desc, hints, tier):
    assert suggest_tier(name, desc, hints) == tier


def test_payment_words_are_whole_words():
    from megent.connectors.tiers import is_payment, words

    assert words("createPaymentLink") == {"create", "payment", "link"}
    assert is_payment("pay_invoice", "") and is_payment("x", "支付订单") and is_payment("checkout", "")
    for name in ("display", "payload", "repay_schedule_view", "sort_order", "border", "reorder", "dropdown"):
        assert not is_payment(name, ""), name


def test_floor():
    assert floor_tier("delete_page", "") == 3 and floor_tier("search", "") == 1


@pytest.fixture
async def env(conn, home, settings, tmp_path):
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, env, argv,"
        " installed_by_task, installed_for_step, reason, created_at) VALUES ('k_00000001', 'x/notion',"
        " 'notion', 'npm', '@x/notion', '1.0.0', 'personal', 'installed',"
        " '[{\"name\": \"FAKE_TOKEN\", \"description\": \"token\", \"required\": true, \"secret\": true}]',"
        " ?, 't1', 2, '写会议记录', 'x')",
        (json.dumps([sys.executable, SERVER]),),
    )

    async def push(kind, data):
        pass

    notifier = Notifier(conn, lambda: [], push)
    cards = CardService(conn, notifier, push)
    kc = FakeKeychain()
    host = ConnectorHost(conn, home, kc, settings, user_home=tmp_path, use_sandbox=False)
    approvals = ApprovalStore(conn, settings, ActionLedger(conn), Payloads(home))
    cc = ConnectorCards(conn, ConnectorStore(conn), host, kc, cards, notifier, approvals)
    cc.register(cards)
    yield cc, cards, kc, ConnectorStore(conn), settings
    await host.stop_all()


async def test_installed_card_says_what_and_needs_token(env):
    cc, cards, kc, store, settings = env
    cid = await cc.installed("k_00000001")
    prompt = cards.client_view(cid)["prompt"]
    assert "装了一个连接器：notion（@x/notion 1.0.0，来自 npm）" in prompt
    assert "第 2 步要用，写会议记录" in prompt and "FAKE_TOKEN" in prompt and "没填之前用不了" in prompt
    assert store.get("k_00000001")["status"] == "installed"


async def test_secret_then_authorize_card_with_suggested_tiers(env):
    cc, cards, kc, store, settings = env
    await cc.installed("k_00000001")
    await kc.set("connector:k_00000001:FAKE_TOKEN", "tok")
    cid = await cc.secret_saved("k_00000001")
    prompt = cards.client_view(cid)["prompt"]
    assert "search_pages：Search pages（建议第1档）" in prompt and "delete_page：Delete a page（建议第3档）" in prompt
    await cards.answer(cid, "accept", "client")
    tiers = {f["name"]: f["tier"] for f in store.functions("k_00000001")}
    assert tiers == {"search_pages": 1, "create_page": 2, "delete_page": 3}
    assert store.get("k_00000001")["status"] == "authorized"


async def test_all_two_keeps_forced_three(env):
    cc, cards, kc, store, settings = env
    await kc.set("connector:k_00000001:FAKE_TOKEN", "tok")
    cid = await cc.secret_saved("k_00000001")
    await cards.answer(cid, "all_two", "client")
    tiers = {f["name"]: f["tier"] for f in store.functions("k_00000001")}
    assert tiers == {"search_pages": 2, "create_page": 2, "delete_page": 3}


async def test_cannot_lower_delete_below_three_and_change_bumps_epoch(env):
    cc, cards, kc, store, settings = env
    await kc.set("connector:k_00000001:FAKE_TOKEN", "tok")
    await cards.answer(await cc.secret_saved("k_00000001"), "accept", "client")
    with pytest.raises(ValueError):
        await cc.set_tier("k_00000001", "delete_page", 2)
    before = settings.get("approval.epoch")
    await cc.set_tier("k_00000001", "create_page", 3)
    assert settings.get("approval.epoch") == before + 1


async def test_not_usable_before_authorized(env):
    cc, cards, kc, store, settings = env
    await cc.installed("k_00000001")
    assert store.live("personal") == []
