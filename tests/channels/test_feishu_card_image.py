# tests/channels/test_feishu_card_image.py
import json

from megent.cards import Card, CardOption, CardService, CardStatus
from megent.channels.feishu.cards import render_card, render_resolved
from megent.channels.feishu.channel import FeishuChannel
from megent.outbox import Notifier, OutboxStore
from tests.fakes import FakeClock, FakeFeishuApi


def card(kind="computer_act"):
    return Card("c1", "t1", kind, {"text": "要在「Chrome」点一下：提交"}, [CardOption("approve", label="同意")],
                CardStatus.OPEN, None, None, {"image": True})


def test_card_with_image():
    body = render_card(card(), "img_1")["body"]["elements"]
    assert body[0] == {"tag": "img", "img_key": "img_1", "alt": {"tag": "plain_text", "content": ""}}
    assert body[1]["tag"] == "button"


def test_resolved_has_no_image():
    els = render_resolved(card(), "已同意")["body"]["elements"]
    assert all(e["tag"] != "img" for e in els)


async def test_channel_uploads_screenshot_once_per_send(conn, settings):
    async def push(*a):
        pass

    notifier = Notifier(conn, lambda: ["feishu"], push, clock=FakeClock())
    cards = CardService(conn, notifier, push)
    api = FakeFeishuApi()
    store = OutboxStore(conn)
    settings.set("feishu.owner_open_id", "ou_owner")
    ch = FeishuChannel(api, settings, cards, store, card_image=lambda card_id: b"\x89PNG fake")

    cid = await cards.create("t1", "computer_act", {"text": "要在「Chrome」点一下：提交"},
                             [CardOption("approve", label="同意")], data={"image": True})
    item = store.mark_attempt_started(store.pending_groups("feishu")[0][0].id)
    r = await ch.deliver(item)
    assert r.ok and api.uploaded_images == 1
    assert '"img_key": "img_1"' in json.dumps(api.sent[-1]["content"])

    # 解决卡片后 patch 为不带图的结果版
    store.mark_sent(item.id, r.external_id)
    cards.record_rendering(cid, "feishu", r.external_id)
    await cards.answer(cid, "approve", via="client")
    upd = store.mark_attempt_started(store.pending_groups("feishu")[0][0].id)
    r2 = await ch.deliver(upd)
    assert r2.ok and all(e["tag"] != "img" for e in api.patched[-1][1]["body"]["elements"])
