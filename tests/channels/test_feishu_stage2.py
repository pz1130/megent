import json
from types import SimpleNamespace

import pytest

from megent.cards import CardService
from megent.channels.feishu.api import LarkFeishuApi, RawMessage
from megent.channels.feishu.backfill import Backfill, ReadPosition
from megent.channels.feishu.inbound import FeishuInbound, parse_event, parse_raw
from megent.control.intake import Intake
from megent.drawers import Drawer
from megent.harness.inbox import Inbox
from megent.harness.route import TaskRouter
from megent.outbox import Notifier, OutboxStore
from tests.fakes import FakeBg, FakeFeishuApi


REPLY_MS = 1763100000000


def event(parent_id):
    message = SimpleNamespace(message_id="om_child", chat_id="oc_1", chat_type="p2p", message_type="text",
                              content=json.dumps({"text": "改短一点"}), create_time=str(REPLY_MS), parent_id=parent_id)
    sender = SimpleNamespace(sender_id=SimpleNamespace(open_id="ou_owner"), sender_type="user")
    return SimpleNamespace(event=SimpleNamespace(message=message, sender=sender))


def sdk_item(**fields):
    return SimpleNamespace(message_id="om_child", chat_id="oc_1", create_time=str(REPLY_MS), msg_type="text",
                           body=SimpleNamespace(content=json.dumps({"text": "改短一点"})),
                           sender=SimpleNamespace(id="ou_owner", id_type="open_id", sender_type="user"), **fields)


def parse_page(*items):
    return LarkFeishuApi._parse_page(SimpleNamespace(data=SimpleNamespace(items=list(items), page_token=None,
                                                                         has_more=False)))


def test_live_reply_parent_is_preserved():
    assert parse_event(event("om_Parent")).parent_id == "om_Parent"
    assert parse_event(event("")).parent_id is None


def test_backfill_reply_parent_is_preserved_and_optional():
    page = parse_page(sdk_item(parent_id="om_Parent"), sdk_item(parent_id=""), sdk_item())
    assert [parse_raw(item).parent_id for item in page.items] == ["om_Parent", None, None]
    legacy = RawMessage("om_plain", "oc_1", REPLY_MS, "ou_owner", "user", "text", '{"text":"hi"}')
    assert parse_raw(legacy).parent_id is None


@pytest.mark.parametrize("from_backfill", [False, True])
async def test_reply_to_progress_routes_to_the_quoted_task(conn, home, tasks, history, settings, from_backfill):
    async def push(*args):
        pass

    async def stop_all(*args):
        pass

    settings.set("feishu.owner_open_id", "ou_owner")
    settings.set("feishu.owner_chat_id", "oc_1")
    quoted = tasks.create(history.new_session("audit"), "Audit report", "client", drawer=Drawer.WORK)
    other = tasks.create(history.new_session("personal"), "Personal reminder", "client", drawer=Drawer.PERSONAL)
    notifier = Notifier(conn, lambda: ["feishu"], push)
    cards = CardService(conn, notifier, push)
    oid = notifier.enqueue(quoted.id, "text", {"text": "Drafted the introduction"}, purpose="progress")
    outbox_id, = conn.execute("SELECT id FROM outbox WHERE outgoing_id=?", (oid,)).fetchone()
    OutboxStore(conn).mark_sent(outbox_id, "om_Parent")
    inbox = Inbox(conn, tasks, history, notifier, home, lambda: None)
    bg = FakeBg([])
    task_router = TaskRouter(conn, tasks, history, cards, bg, notifier)
    intake = Intake(conn, home, tasks, history, stop_all, lambda: None, task_router=task_router, inbox=inbox)
    api = FakeFeishuApi()
    positions = ReadPosition(conn)
    inbound = FeishuInbound(settings, intake, api, home, positions=positions)

    if from_backfill:
        positions.advance("oc_1", REPLY_MS - 1000, "om_Parent")
        api.history = parse_page(sdk_item(parent_id="om_Parent")).items
        assert await Backfill(api, positions, inbound, settings).run() == 1
    else:
        await inbound.on_message(parse_event(event("om_Parent")))

    assert [entry["text"] for entry in inbox.unread(quoted.id)] == ["改短一点"]
    assert inbox.unread(other.id) == []
    assert cards.open_cards() == []
    assert bg.calls == []
