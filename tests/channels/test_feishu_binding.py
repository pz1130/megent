# tests/channels/test_feishu_binding.py
import pytest
from megent.channels.feishu.binding import Binding, BINDING_WINDOW_S
from megent.channels.feishu.backfill import ReadPosition
from megent.channels.feishu.inbound import ParsedMessage
from megent.cards import CardService
from megent.outbox import Notifier
from tests.fakes import FakeClock

def pm(mid="om_1", sender="ou_jc", text="我是 Alex", chat_type="p2p", ms=5_000):
    return ParsedMessage(mid, "oc_jc", chat_type, sender, "user", "text", text, None, None, ms, None)

@pytest.fixture
def env(conn, settings):
    clock = FakeClock(); pushed = []
    async def push(m, p): pushed.append((m, p))
    notifier = Notifier(conn, lambda: ["feishu"], push, clock=clock)
    cards = CardService(conn, notifier, push)
    positions = ReadPosition(conn)
    return Binding(settings, notifier, cards, positions, clock=clock), cards, settings, positions, clock, conn

async def test_begin_notifies_client_only(env):
    b, cards, settings, positions, clock, conn = env
    await b.begin()
    assert b.active() and conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0

async def test_offer_creates_client_only_card(env):
    b, cards, settings, positions, clock, conn = env
    await b.begin(); await b.offer(pm())
    [card] = cards.open_cards()
    assert card.kind == "binding" and card.prompt["params"]["text"] == "我是 Alex"
    assert conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0
    assert not b.active()

async def test_yes_binds_and_sets_position(env):
    b, cards, settings, positions, clock, conn = env
    await b.begin(); await b.offer(pm())
    await cards.answer(cards.open_cards()[0].id, "yes", via="client")
    assert settings.get("feishu.owner_open_id") == "ou_jc" and settings.get("feishu.owner_chat_id") == "oc_jc"
    assert positions.get("oc_jc") == (5_000, "om_1")

async def test_no_keeps_unbound_and_waits_again(env):
    b, cards, settings, positions, clock, conn = env
    await b.begin(); await b.offer(pm())
    await cards.answer(cards.open_cards()[0].id, "no", via="client")
    assert settings.get("feishu.owner_open_id") is None and b.active()

async def test_expired_window_ignores(env):
    b, cards, settings, positions, clock, conn = env
    await b.begin(); clock.advance(BINDING_WINDOW_S + 1)
    await b.offer(pm())
    assert cards.open_cards() == [] and not b.active()

async def test_second_message_while_pending_ignored(env):
    b, cards, settings, positions, clock, conn = env
    await b.begin(); await b.offer(pm()); await b.offer(pm(mid="om_2", sender="ou_other"))
    assert len(cards.open_cards()) == 1

async def test_rebinding_voids_old_card(env):
    b, cards, settings, positions, clock, conn = env
    await b.begin(); await b.offer(pm(mid="om_a", sender="ou_stranger"))
    old = cards.open_cards()[0].id
    await b.begin()                                              # 重新点"绑定"：旧卡作废
    assert not (await cards.answer(old, "yes", via="client")).accepted
    await b.offer(pm(mid="om_b", sender="ou_jc"))
    await cards.answer(cards.open_cards()[0].id, "yes", via="client")
    assert settings.get("feishu.owner_open_id") == "ou_jc"

async def test_stale_card_cannot_confirm_current_candidate(env):
    from megent.cards import CardOption
    b, cards, settings, positions, clock, conn = env
    await b.begin(); await b.offer(pm(mid="om_b", sender="ou_jc"))      # 当前候选是 ou_jc
    # 一张不属于这一轮的旧卡（例如重启前留下、没来得及作废的），上面是别人的账号
    stale = await cards.create(None, "binding", {"text": "旧卡"}, [CardOption("yes", label="是我"), CardOption("no", label="不是")],
                               channels=[], data={"round": "old-round", "open_id": "ou_stranger", "chat_id": "oc_x",
                                                  "create_time_ms": 1, "message_id": "om_old", "expires_at": clock() + 600})
    await cards.answer(stale, "yes", via="client")
    assert settings.get("feishu.owner_open_id") is None          # 既没绑上旧卡的账号，也没绑上当前候选

async def test_click_while_card_is_still_being_pushed_binds(env, monkeypatch):
    """第二十一轮审阅：卡一写进库就可能被点，那时候选必须已经登记好。"""
    import asyncio
    b, cards, settings, positions, clock, conn = env
    await b.begin()
    gate = asyncio.Event(); real_push = cards.push
    async def slow_push(method, params):
        if method == "home.changed":
            await gate.wait()                                   # create 卡在最后一次推送上
        await real_push(method, params)
    monkeypatch.setattr(cards, "push", slow_push)
    offering = asyncio.create_task(b.offer(pm()))
    for _ in range(100):
        if cards.open_cards(): break
        await asyncio.sleep(0.01)
    cid = cards.open_cards()[0].id                              # 卡已经可见，offer 还没返回
    assert (await cards.answer(cid, "yes", via="client")).accepted
    assert settings.get("feishu.owner_open_id") == "ou_jc"      # 绑上了，不是"卡处理了、账号没绑"
    gate.set(); await asyncio.wait_for(offering, 2)
    assert settings.get("feishu.owner_open_id") == "ou_jc" and not b.active()   # offer 收尾时没把状态改回去

async def test_expired_card_is_ignored(env):
    b, cards, settings, positions, clock, conn = env
    await b.begin(); await b.offer(pm())
    cid = cards.open_cards()[0].id
    clock.advance(BINDING_WINDOW_S + 1)
    await cards.answer(cid, "yes", via="client")
    assert settings.get("feishu.owner_open_id") is None

async def test_failure_while_binding_leaves_card_open_and_unbound(env, monkeypatch):
    b, cards, settings, positions, clock, conn = env
    await b.begin(); await b.offer(pm())
    cid = cards.open_cards()[0].id
    real = positions.advance
    def crash(*a, **kw): raise RuntimeError("crash after the owner was written")
    monkeypatch.setattr(positions, "advance", crash)
    with pytest.raises(RuntimeError):
        await cards.answer(cid, "yes", via="client")
    assert cards.is_open(cid) and settings.get("feishu.owner_open_id") is None     # 一起作废：没有"卡处理了、账号没绑上"
    monkeypatch.setattr(positions, "advance", real)
    assert (await cards.answer(cid, "yes", via="client")).accepted                  # 再点一次就绑上
    assert settings.get("feishu.owner_open_id") == "ou_jc" and not b.active()

async def test_message_while_begin_is_voiding_old_cards_makes_no_dead_card(env, monkeypatch):
    """审阅：begin 作废旧卡、在等推送时来了一条消息，不能用旧轮次造出一张点了也没用的卡。"""
    import asyncio
    from megent.cards import CardOption
    b, cards, settings, positions, clock, conn = env
    await b.begin()
    stale = await cards.create(None, "binding", {"text": "旧卡"}, [CardOption("yes", label="是我")], channels=[])
    gate = asyncio.Event(); real_push = cards.push
    async def slow_push(method, params):
        if method == "card.updated":
            await gate.wait()
        await real_push(method, params)
    monkeypatch.setattr(cards, "push", slow_push)
    beginning = asyncio.create_task(b.begin())
    for _ in range(100):
        if not cards.is_open(stale): break
        await asyncio.sleep(0.01)
    await b.offer(pm())                                          # begin 还卡在推送上
    gate.set(); await asyncio.wait_for(beginning, 2)
    assert cards.open_cards() == [] and b.active()               # 消息没被吃掉成一张死卡；新窗口在等

async def test_finishing_a_binding_does_not_close_a_window_reopened_meanwhile(env, monkeypatch):
    """审阅：点"是我"之后、收尾之前又点了一次"绑定"，收尾不能把新窗口关掉。"""
    import asyncio
    b, cards, settings, positions, clock, conn = env
    await b.begin(); await b.offer(pm())
    cid = cards.open_cards()[0].id
    gate = asyncio.Event(); real_push = cards.push
    async def slow_push(method, params):
        if method == "card.updated":
            await gate.wait()
        await real_push(method, params)
    monkeypatch.setattr(cards, "push", slow_push)
    answering = asyncio.create_task(cards.answer(cid, "yes", via="client"))
    for _ in range(100):
        if settings.get("feishu.owner_open_id"): break
        await asyncio.sleep(0.01)
    await b.begin()                                              # 重新绑定
    gate.set(); await asyncio.wait_for(answering, 2)
    assert b.active()

@pytest.mark.parametrize("sender,stype", [(None, "user"), ("cli_app", "app")])
async def test_offer_ignores_message_without_a_user_sender(env, sender, stype):
    b, cards, settings, positions, clock, conn = env
    await b.begin()
    m = ParsedMessage("om_1", "oc_jc", "p2p", sender, stype, "text", "hi", None, None, 5_000, None)
    await b.offer(m)
    assert cards.open_cards() == [] and b.active()
