# tests/test_cards.py
import pytest
from megent.cards import CardService, CardOption, is_still_valid, on_sent_recorder
from megent.outbox import Notifier, OutboxStore, OutgoingKind
from tests.fakes import FakeClock

@pytest.fixture
def env(conn):
    pushed = []
    async def push(m, p): pushed.append((m, p))
    notifier = Notifier(conn, lambda: ["feishu"], push, clock=FakeClock())
    return CardService(conn, notifier, push), pushed, conn

OPTS = [CardOption("a", label_key="card.test.option_a"), CardOption("b", label_key="card.test.option_b")]
PROMPT = {"text_key": "card.test.prompt", "params": {}}

def rows(conn, kind):
    import json
    return [json.loads(b) for (b,) in conn.execute(
        "SELECT g.body FROM outbox o JOIN outgoing g ON g.id = o.outgoing_id WHERE g.kind=? ORDER BY o.id", (kind,))]

async def test_client_first_then_feishu_click_is_noop(env):
    cards, pushed, conn = env
    cid = await cards.create("t1", "test", PROMPT, OPTS)
    cards.record_rendering(cid, "feishu", "om_1")
    assert (await cards.answer(cid, "a", via="client")).accepted
    r = await cards.answer(cid, "b", via="feishu")
    assert not r.accepted and r.already_via == "client"
    assert rows(conn, "card_update") == [{"card_id": cid, "text_key": "card.resolved_in.client"}]
    assert cards.get(cid).answer == "a"

async def test_feishu_first_pushes_client_update_and_saves_a_feishu_update(env):
    cards, pushed, conn = env
    cid = await cards.create("t1", "test", PROMPT, OPTS)
    cards.record_rendering(cid, "feishu", "om_1")
    await cards.answer(cid, "a", via="feishu")
    assert ("card.updated", {"card_id": cid, "status": "answered", "answered_via": "feishu"}) in pushed
    assert rows(conn, "card_update") == [{"card_id": cid, "text_key": "card.resolved_in.feishu"}]   # 回调没回上也改得过来

async def test_invalid_option_rejected(env):
    cards, _, _ = env
    cid = await cards.create("t1", "test", PROMPT, OPTS)
    with pytest.raises(ValueError):
        await cards.answer(cid, "zzz", via="client")
    assert cards.is_open(cid)

async def test_void_for_task(env):
    cards, pushed, _ = env
    a = await cards.create("t1", "test", PROMPT, OPTS); b = await cards.create("t2", "test", PROMPT, OPTS)
    assert await cards.void_for_task("t1") == 1
    assert not cards.is_open(a) and cards.is_open(b)
    assert (await cards.answer(a, "a", via="client")).already_via == "void"

async def test_outbox_hooks(env):
    cards, _, conn = env
    cid = await cards.create("t1", "test", PROMPT, OPTS)
    item = OutboxStore(conn).pending_groups("feishu")[0][0]
    assert is_still_valid(cards)(item) is True
    on_sent_recorder(cards, "feishu")(item, "om_9")
    assert cards.rendering(cid, "feishu") == "om_9"
    await cards.answer(cid, "a", via="client")
    assert is_still_valid(cards)(item) is False

async def test_on_answer_callback(env):
    cards, _, _ = env
    got, after = [], []
    def cb(card, option):
        got.append((card.kind, option)); return []
    cards.on_answer("binding", cb, after_commit=lambda card, option: after.append(option))
    cid = await cards.create(None, "binding", {"text": "x"}, OPTS)
    await cards.answer(cid, "b", via="client")
    assert got == [("binding", "b")] and after == ["b"]

async def test_answer_and_callback_commit_together(env):
    cards, pushed, conn = env
    calls = {"n": 0}
    def cb(card, option):
        calls["n"] += 1
        oid = cards.notifier.enqueue(None, OutgoingKind.TEXT, {"text": "bound-ok"}, channels=[])
        if calls["n"] == 1:
            raise RuntimeError("crash in the middle of the answer")
        return [oid]
    cards.on_answer("binding", cb)
    cid = await cards.create(None, "binding", {"text": "x"}, OPTS, channels=[])
    bound = lambda: conn.execute("SELECT count(*) FROM outgoing WHERE body LIKE '%bound-ok%'").fetchone()[0]
    with pytest.raises(RuntimeError):
        await cards.answer(cid, "a", via="client")
    assert cards.is_open(cid) and bound() == 0                     # 卡没被标成已答，回调写的也没留下
    assert (await cards.answer(cid, "a", via="client")).accepted   # 再点一次照常处理
    assert bound() == 1 and cards.get(cid).answer == "a"
    assert any(m == "chat.appended" and p["item"]["body"].get("text") == "bound-ok" for m, p in pushed)   # 提交后推给客户端

async def test_answer_while_feishu_send_in_flight_still_updates_feishu(env):
    cards, pushed, conn = env
    cid = await cards.create("t1", "test", PROMPT, OPTS)
    item = OutboxStore(conn).pending_groups("feishu")[0][0]
    await cards.answer(cid, "a", via="client")              # 飞书那张还在发，消息编号还没登记
    assert rows(conn, "card_update") == []
    on_sent_recorder(cards, "feishu")(item, "om_late")       # 发送返回了
    assert cards.rendering(cid, "feishu") == "om_late"
    assert rows(conn, "card_update") == [{"card_id": cid, "text_key": "card.resolved_in.client"}]

async def test_no_double_update_when_answered_after_rendering(env):
    cards, pushed, conn = env
    cid = await cards.create("t1", "test", PROMPT, OPTS)
    item = OutboxStore(conn).pending_groups("feishu")[0][0]
    on_sent_recorder(cards, "feishu")(item, "om_1")          # 先登记，卡还开着，不补
    await cards.answer(cid, "a", via="client")               # 后回答，由 answer 补
    assert rows(conn, "card_update") == [{"card_id": cid, "text_key": "card.resolved_in.client"}]

async def test_card_data_persists_and_void_kind(env):
    cards, pushed, conn = env
    cid = await cards.create(None, "binding", {"text": "x"}, OPTS, channels=[], data={"round": "r1", "open_id": "ou_1"})
    other = await cards.create("t1", "test", PROMPT, OPTS)
    assert CardService(conn, cards.notifier, lambda *a: None).get(cid).data == {"round": "r1", "open_id": "ou_1"}   # 从库里读回
    assert cards.get(other).data == {}
    assert await cards.void_kind("binding") == 1
    assert not cards.is_open(cid) and cards.is_open(other)

async def test_card_prompt_redacted(env):
    cards, _, conn = env
    key = "sk-ant-api03-" + "c" * 40
    cid = await cards.create(None, "binding", {"text_key": "binding.is_this_you", "params": {"text": key}}, OPTS)
    assert key not in "".join(conn.execute("SELECT prompt, options FROM cards WHERE id=?", (cid,)).fetchone())
    assert cards.get(cid).prompt["params"]["text"] == "[已脱敏:anthropic]"
