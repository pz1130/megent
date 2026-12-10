# tests/control/test_general_no_duplicate.py
"""主聊天里说一句、开了一件新事：这句话在主聊天里只出现一次（列表里、推送里都是），也不多出"已归到"那行。
带时间的话（"下周一"）会先记一遍看是不是定时任务；不是的话交给新事，那件事又记一遍——以前就出现两遍。"""

TEXT = "帮我起草下周一的周会议程"


def _said(items, text=TEXT):
    return [i for i in items if i.get("who") == "you" and i.get("text") == text]


def _pushed(h):
    return list(h.outgoing)


async def test_plain_message_shows_once(api3):
    h = api3
    h.bg.outputs = [{"target": "new", "clear": True}]
    await h.call("chat.send", {"client_msg_id": "m1", "text": "帮我起草周会议程"})
    general = await h.call("chat.list", {"conversation": "general"})
    assert len(_said(general, "帮我起草周会议程")) == 1
    assert not [i for i in _pushed(h) if i.get("kind") == "routed"]   # 事就在主聊天里，不推"已归到"


async def test_message_with_time_that_is_not_a_schedule_shows_once(api3):
    h = api3
    h.commands.schedules, h.commands.bg = h.schedules, h.bg
    h.bg.outputs = [{"is_schedule": False}, {"target": "new", "clear": True}]
    r = await h.call("chat.send", {"client_msg_id": "m1", "text": TEXT})
    assert r["task_id"] is not None
    general = await h.call("chat.list", {"conversation": "general"})
    mine = _said(general)
    assert len(mine) == 1 and mine[0]["task_id"] == r["task_id"]
    assert len(_said(_pushed(h))) == 1
    conv = [c for c in (await h.call("conv.list"))["conversations"] if c["id"] == "general"]
    assert conv


async def test_message_with_time_in_new_conversation_stays_out_of_general(api3):
    h = api3
    h.commands.schedules, h.commands.bg = h.schedules, h.bg
    h.bg.outputs = [{"is_schedule": False}]
    r = await h.call("chat.send", {"client_msg_id": "m1", "text": TEXT, "new_conversation": True})
    assert r["conversation"] == f"t:{r['task_id']}"
    assert _said(await h.call("chat.list", {"conversation": "general"})) == []
    assert len(_said(await h.call("chat.list", {"conversation": r["conversation"]}))) == 1
    assert [i["conversation"] for i in _said(_pushed(h))] == [r["conversation"]]


async def test_real_schedule_still_shows_the_words_in_general(api3):
    h = api3
    h.commands.schedules, h.commands.bg = h.schedules, h.bg
    h.bg.outputs = [{"is_schedule": True, "kind": "reminder", "rule": {"type": "once", "at": "2099-01-01T08:00"},
                     "task_text": "喝水", "drawer_hint": None}]
    await h.call("chat.send", {"client_msg_id": "m1", "text": "3 分钟后提醒我：喝水"})
    assert len(_said(await h.call("chat.list", {"conversation": "general"}), "3 分钟后提醒我：喝水")) == 1
    assert len(_said(_pushed(h), "3 分钟后提醒我：喝水")) == 1
