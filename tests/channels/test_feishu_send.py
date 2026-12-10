# tests/channels/test_feishu_send.py
import pytest
from megent.channels.feishu.channel import FeishuChannel
from megent.channels.feishu.api import FeishuError
from megent.cards import CardService, CardOption
from megent.outbox import Notifier, OutboxStore, OutgoingKind
from tests.fakes import FakeFeishuApi, FakeClock

@pytest.fixture
def env(conn, settings):
    async def push(*a): pass
    notifier = Notifier(conn, lambda: ["feishu"], push, clock=FakeClock())
    cards = CardService(conn, notifier, push)
    api = FakeFeishuApi(); store = OutboxStore(conn)
    settings.set("feishu.owner_open_id", "ou_owner")
    return FeishuChannel(api, settings, cards, store), api, notifier, cards, store, settings

def head(store):
    """排在最前面的那条，像发件箱那样先 mark_attempt_started（定下发送编号）再交给渠道。"""
    return store.mark_attempt_started(store.pending_groups("feishu")[0][0].id)

async def test_text_uses_outbox_id_as_uuid_and_current_language(env):
    ch, api, notifier, cards, store, settings = env
    await notifier.say("t1", OutgoingKind.TEXT, {"text_key": "health.ok", "params": {}})
    item = head(store)
    r = await ch.deliver(item)
    assert r.ok and r.external_id == "om_sent_1"
    assert api.sent[0] == {"to": "ou_owner", "msg_type": "text", "content": {"text": "一切正常"}, "uuid": str(item.id)}

async def test_not_bound_is_soft_failure(env):
    ch, api, notifier, cards, store, settings = env
    settings.set("feishu.owner_open_id", None)
    await notifier.say("t1", OutgoingKind.TEXT, {"text": "x"})
    r = await ch.deliver(head(store))
    assert not r.ok and not r.permanent and r.channel_down and r.error == "not_bound" and api.sent == []

async def test_card_rendered_with_callback_values(env):
    ch, api, notifier, cards, store, settings = env
    cid = await cards.create("t1", "test", {"text_key": "card.test.prompt", "params": {}},
                             [CardOption("a", label_key="card.test.option_a"), CardOption("b", label_key="card.test.option_b")])
    await ch.deliver(head(store))
    card = api.sent[0]["content"]
    assert api.sent[0]["msg_type"] == "interactive" and card["schema"] == "2.0"
    buttons = card["body"]["elements"]
    assert [b["behaviors"][0]["value"] for b in buttons] == [{"card_id": cid, "option": "a"}, {"card_id": cid, "option": "b"}]
    assert card["header"]["title"]["content"] == "测试卡：随便选一个"

async def test_card_update_patches_rendered_message(env):
    ch, api, notifier, cards, store, settings = env
    cid = await cards.create("t1", "test", {"text": "选"}, [CardOption("a", label="一")])
    store.mark_sent(head(store).id, "om_card"); cards.record_rendering(cid, "feishu", "om_card")
    await cards.answer(cid, "a", via="client")
    r = await ch.deliver(head(store))
    assert r.ok and api.patched[0][0] == "om_card"
    assert api.patched[0][1]["body"]["elements"] == [{"tag": "markdown", "content": "已在客户端处理"}]

async def test_card_update_without_rendering_is_permanent(env):
    ch, api, notifier, cards, store, settings = env
    await notifier.say("t1", OutgoingKind.CARD_UPDATE, {"card_id": "c_missing", "text_key": "card.resolved_in.client"})
    assert (await ch.deliver(head(store))).permanent

async def test_feishu_error_mapping(env, monkeypatch):
    ch, api, notifier, cards, store, settings = env
    await notifier.say("t1", OutgoingKind.TEXT, {"text": "x"})
    api.errors = [FeishuError(99991400, "rate limited", permanent=False),
                  FeishuError(12345, "this message is bad", permanent=False)]
    r = await ch.deliver(head(store))
    assert not r.ok and not r.permanent and r.channel_down and r.error == "feishu:99991400"
    r = await ch.deliver(head(store))
    assert not r.ok and not r.permanent and not r.channel_down and r.error == "feishu:12345"

async def unclear_attempt(ch, api, store):
    """往外发了一次，结果不明（超时）。返回之后的 item（带着存下的 sent_payload）。"""
    api.errors = [TimeoutError()]
    r = await ch.deliver(head(store))
    assert not r.ok and r.channel_down
    return head(store)

async def test_reconcile_finds_what_feishu_already_has(env):
    from tests.fakes import raw
    ch, api, notifier, cards, store, settings = env
    settings.set("feishu.owner_chat_id", "oc_1")
    await notifier.say("t1", OutgoingKind.TEXT, {"text": "交付好了"})
    item = await unclear_attempt(ch, api, store)
    assert item.sent_payload == {"msg_type": "text", "content": {"text": "交付好了"}}
    assert await ch.reconcile(item) is None                              # 飞书里没有：确认没发出去
    api.history = [raw("om_me", 2_000_000_000_000, text="交付好了"),       # Alex 自己发的同一句话，不算
                   raw("om_bot", 2_000_000_000_001, sender="cli_bot", sender_type="app", text="交付好了")]
    r = await ch.reconcile(item)
    assert r.ok and r.external_id == "om_bot"

async def test_reconcile_never_reuses_a_message_already_claimed(env):
    from tests.fakes import raw
    ch, api, notifier, cards, store, settings = env
    settings.set("feishu.owner_chat_id", "oc_1")
    await notifier.say("t1", OutgoingKind.TEXT, {"text": "好的"})
    store.mark_sent(head(store).id, "om_old")                            # 之前那句"好的"已经发出、记在第一行上
    await notifier.say("t1", OutgoingKind.TEXT, {"text": "好的"})
    item = await unclear_attempt(ch, api, store)                         # 第二句"好的"结果不明
    api.history = [raw("om_old", 2_000_000_000_000, sender="cli_bot", sender_type="app", text="好的")]
    assert await ch.reconcile(item) is None                              # 唯一一条同样的话已经属于第一行：确认没发出去
    api.history.append(raw("om_new", 2_000_000_000_005, sender="cli_bot", sender_type="app", text="好的"))
    assert (await ch.reconcile(item)).external_id == "om_new"

async def test_reconcile_file_by_its_own_file_key_not_by_name(env, tmp_path):
    from tests.fakes import raw
    ch, api, notifier, cards, store, settings = env
    settings.set("feishu.owner_chat_id", "oc_1")
    f = tmp_path / "report.pdf"; f.write_bytes(b"%PDF-new")
    await notifier.say("t1", OutgoingKind.FILE, {"path": str(f), "name": "report.pdf"})
    item = await unclear_attempt(ch, api, store)
    assert item.sent_payload == {"msg_type": "file", "content": {"file_key": "fk_1"}}
    api.history = [raw("om_old_pdf", 2_000_000_000_000, sender="cli_bot", sender_type="app", msg_type="file",
                       content={"file_key": "fk_old", "file_name": "report.pdf"})]   # 以前发过的同名文件，没被认领
    assert await ch.reconcile(item) is None                              # 文件名一样也不认：这份确认没发出去
    r = await ch.deliver(head(store))                                    # 重发：用存下的 file_key，不再上传
    assert r.ok and len(api.uploaded) == 1 and api.sent[-1]["content"] == {"file_key": "fk_1"}

async def test_reconcile_finds_card_in_raw_card_json(env):
    """第十三轮审阅：按钮回调里的 card_id 只在发送时的原始卡片 JSON 里有。回执丢了，要靠它从列表里认回这张卡。"""
    import json
    from tests.fakes import raw
    ch, api, notifier, cards, store, settings = env
    settings.set("feishu.owner_chat_id", "oc_1")
    cid = await cards.create("t1", "test", {"text": "选"}, [CardOption("a", label="一")])
    item = await unclear_attempt(ch, api, store)
    sent = item.sent_payload["content"]                                 # 飞书按 user_card_content 返回的就是它
    other = json.loads(json.dumps(sent).replace(cid, "c_000000000000"))  # 别的卡：样子一样，编号不同
    api.history = [raw("om_other", 2_000_000_000_000, sender="cli_bot", sender_type="app", msg_type="interactive", content=other)]
    assert await ch.reconcile(item) is None                              # 别的卡不认：确认没发出去
    api.history.append(raw("om_card", 2_000_000_000_001, sender="cli_bot", sender_type="app", msg_type="interactive", content=sent))
    r = await ch.reconcile(item)
    assert r.ok and r.external_id == "om_card"                           # 认回来了，不会再发一张

async def test_reconcile_waits_when_cards_come_back_converted(env):
    from tests.fakes import raw
    ch, api, notifier, cards, store, settings = env
    settings.set("feishu.owner_chat_id", "oc_1")
    await cards.create("t1", "test", {"text": "选"}, [CardOption("a", label="一")])
    item = await unclear_attempt(ch, api, store)
    converted = {"title": "选", "elements": [[{"tag": "button", "text": {"tag": "plain_text", "content": "一"}}]]}   # 转换后的样子：没有回调值
    api.history = [raw("om_card", 2_000_000_000_000, sender="cli_bot", sender_type="app", msg_type="interactive", content=converted)]
    r = await ch.reconcile(item)
    assert not r.ok and r.channel_down and r.error == "reconcile:card_format"   # 认不出就不下"没发出去"的结论，不重发

async def test_retry_sends_the_saved_payload_even_after_language_change(env):
    ch, api, notifier, cards, store, settings = env
    from megent.i18n import set_default_lang
    await notifier.say("t1", OutgoingKind.TEXT, {"text_key": "health.ok", "params": {}})
    await unclear_attempt(ch, api, store)
    set_default_lang("en")
    try:
        await ch.deliver(head(store))
    finally:
        set_default_lang("zh-Hans")
    assert api.sent[-1]["content"] == {"text": "一切正常"}               # 第一次定下的内容，不是重新翻译的

async def test_reconcile_unreachable_is_channel_down(env):
    ch, api, notifier, cards, store, settings = env
    settings.set("feishu.owner_chat_id", "oc_1")
    await notifier.say("t1", OutgoingKind.TEXT, {"text": "x"})
    item = await unclear_attempt(ch, api, store)
    async def broken(*a, **kw): raise TimeoutError()
    api.list_messages = broken
    r = await ch.reconcile(item)
    assert not r.ok and r.channel_down                                   # 查不了：不发，等下次

async def test_deliver_uses_only_the_stored_uuid(env):
    """第十七轮审阅：渠道不按时间自己算编号，过了多久都一样；换编号只由发件箱在核对之后做。"""
    from megent.outbox import DEDUPE_SAFE_S
    ch, api, notifier, cards, store, settings = env
    await notifier.say("t1", OutgoingKind.TEXT, {"text": "x"})
    item = head(store)
    late = FeishuChannel(api, settings, cards, store, clock=lambda: item.uuid_issued_at + DEDUPE_SAFE_S + 1)
    await late.deliver(item)                                             # 时间过了期限，编号也不变
    store.rotate_uuid(item.id); item = store.mark_attempt_started(item.id)
    await late.deliver(item)
    assert [m["uuid"] for m in api.sent] == [str(item.id), f"{item.id}-1"]

async def test_unavailable_is_channel_down_unexpected_is_this_message(env):
    from megent.channels.feishu.api import FeishuUnavailable
    ch, api, notifier, cards, store, settings = env
    await notifier.say("t1", OutgoingKind.TEXT, {"text": "x"})
    api.errors = [FeishuUnavailable("token:ConnectError"), KeyError("a bug somewhere")]
    r = await ch.deliver(head(store))
    assert not r.ok and r.channel_down and r.error == "unavailable:token:ConnectError"
    r = await ch.deliver(head(store))                                    # 没想到的异常不往外抛，只算这一条的问题
    assert not r.ok and not r.channel_down and not r.permanent and r.error == "unexpected:KeyError"

async def test_missing_attachment_fails_only_that_message(env, tmp_path):
    ch, api, notifier, cards, store, settings = env
    await notifier.say("t1", OutgoingKind.FILE, {"path": str(tmp_path / "gone.pdf"), "name": "gone.pdf"})
    r = await ch.deliver(head(store))
    assert not r.ok and not r.channel_down and not r.permanent and r.error == "local:FileNotFoundError"
    assert api.uploaded == [] and api.sent == []

async def test_missing_attachment_does_not_block_other_tasks(env, tmp_path):
    from megent.outbox import OutboxSender
    ch, api, notifier, cards, store, settings = env
    await notifier.say("t1", OutgoingKind.FILE, {"path": str(tmp_path / "gone.pdf"), "name": "gone.pdf"})
    await notifier.say("t2", OutgoingKind.TEXT, {"text": "别的任务的回复"})
    await OutboxSender(ch, store, lambda item: True).run_once()
    assert [m["content"] for m in api.sent] == [{"text": "别的任务的回复"}]     # 渠道没被当成不通，t2 照常发出

async def test_file_upload_then_send(env, tmp_path):
    ch, api, notifier, cards, store, settings = env
    f = tmp_path / "报告.docx"; f.write_bytes(b"PK..")
    await notifier.say("t1", OutgoingKind.FILE, {"path": str(f), "name": "报告.docx"})
    await ch.deliver(head(store))
    assert api.uploaded == [("报告.docx", b"PK..")]
    assert api.sent[0]["msg_type"] == "file" and api.sent[0]["content"] == {"file_key": "fk_1"}

async def test_reconcile_never_raises(env, monkeypatch):
    """终审后加的：核对过程中出意外，不能往外抛（会卡住整个飞书发送循环），按"查不了"等下次。"""
    import sqlite3
    from tests.fakes import raw
    ch, api, notifier, cards, store, settings = env
    settings.set("feishu.owner_chat_id", "oc_1")
    await notifier.say("t1", OutgoingKind.TEXT, {"text": "x"})
    item = await unclear_attempt(ch, api, store)
    api.history = [raw("om_bot", 2_000_000_000_000, sender="cli_bot", sender_type="app", text="x")]
    def broken(*a): raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(store, "is_claimed", broken)
    r = await ch.reconcile(item)
    assert not r.ok and r.channel_down and r.error == "reconcile:OperationalError"

async def test_reconcile_waits_when_more_pages_but_no_token(env):
    """终审后加的：飞书说还有下一页、却没给翻页编号，不能当成"翻完了没找到"去重发。"""
    from megent.channels.feishu.api import Page
    ch, api, notifier, cards, store, settings = env
    settings.set("feishu.owner_chat_id", "oc_1")
    await notifier.say("t1", OutgoingKind.TEXT, {"text": "x"})
    item = await unclear_attempt(ch, api, store)
    async def truncated(*a): return Page(items=[], page_token=None, has_more=True)
    api.list_messages = truncated
    r = await ch.reconcile(item)
    assert not r.ok and r.channel_down
