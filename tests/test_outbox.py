# tests/test_outbox.py
import asyncio, time
import pytest
from megent.outbox import Notifier, OutboxStore, OutboxSender, OutgoingKind, BACKOFF
from tests.fakes import FakeClock, FakeChannel

@pytest.fixture
def env(conn):
    clock = FakeClock(); pushed = []
    async def push(method, params): pushed.append((method, params))
    channels = ["feishu"]
    notifier = Notifier(conn, lambda: list(channels), push, clock=clock)
    store = OutboxStore(conn, clock=clock)
    ch = FakeChannel(clock)
    sender = OutboxSender(ch, store, lambda item: True, clock=clock)
    return notifier, store, sender, ch, clock, pushed, channels, conn

async def say(notifier, text, task="t1"):
    return await notifier.say(task, OutgoingKind.TEXT, {"text": text})

async def test_say_writes_outgoing_and_one_row_per_channel(env):
    notifier, store, sender, ch, clock, pushed, channels, conn = env
    await say(notifier, "hi")
    assert conn.execute("SELECT count(*) FROM outgoing").fetchone()[0] == 1
    assert conn.execute("SELECT channel, status FROM outbox").fetchall() == [("feishu", "pending")]
    assert pushed[0][0] == "chat.appended"

async def test_say_with_explicit_empty_channels_is_client_only(env):
    notifier, store, sender, ch, clock, pushed, channels, conn = env
    await notifier.say(None, OutgoingKind.TEXT, {"text_key": "binding.started", "params": {}}, channels=[])
    assert conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0

async def test_order_within_task_and_channel(env):
    notifier, store, sender, ch, clock, *_ = env
    await say(notifier, "收到"); await say(notifier, "交付")
    ch.down_until = clock() + 1
    await sender.run_once()
    assert ch.visible == [] and [a[0] for a in ch.attempts] == [1]      # 第二条没试
    clock.advance(5); await sender.run_once()
    assert ch.visible == ["收到", "交付"]

async def test_item_voided_while_previous_send_is_in_flight_is_never_sent(env, monkeypatch):
    notifier, store, sender, ch, *_ = env
    await say(notifier, "first")
    await say(notifier, "forgotten")
    deliver = ch.deliver

    async def void_next(item):
        store.void(2, "forgotten")
        return await deliver(item)

    monkeypatch.setattr(ch, "deliver", void_next)
    assert await sender.run_once() == 1
    assert ch.visible == ["first"]

async def test_backoff_schedule(env):
    notifier, store, sender, ch, clock, *_ = env
    await say(notifier, "x"); ch.fail_ids = {1}
    times = []
    for _ in range(8):
        await sender.run_once(); times.append(clock())
        clock.t = store.pending_groups("feishu")[0][0].next_attempt_at
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert gaps == [5, 10, 20, 40, 80, 160, 300]

async def test_outage_ten_minutes_delivers_in_order_without_dupes(env):
    notifier, store, sender, ch, clock, *_ = env
    start = clock(); ch.down_until = start + 600
    for i in range(3):
        await say(notifier, f"m{i}"); clock.advance(30); await sender.run_once()
    while clock() < start + 590:
        clock.advance(1); await sender.run_once()
    assert ch.visible == [] and store.channel_problem("feishu")["params"]["reason"] == "network down"
    while clock() < start + 1300:
        clock.advance(1); await sender.run_once()
    assert ch.visible == ["m0", "m1", "m2"] and store.channel_problem("feishu") is None

async def test_channel_down_backs_off_per_channel(env):
    notifier, store, sender, ch, clock, *_ = env
    start = clock(); ch.down_until = start + 10_000
    await say(notifier, "a", task="t1"); await say(notifier, "b", task="t2")
    for _ in range(40):
        await sender.run_once(); clock.advance(1)
    # 整个渠道按 5、10、20 秒退避；每次只试一条，不会两个任务各试一遍
    assert [(i, t - start) for i, t in ch.attempts] == [(1, 0), (1, 5), (1, 15), (1, 35)]

async def test_later_item_due_does_not_force_retry_of_head(env):
    notifier, store, sender, ch, clock, *_ = env
    start = clock()
    await say(notifier, "第一条"); ch.fail_ids = {1}
    await sender.run_once()                          # 第一条自己失败，5 秒后才能再试
    await say(notifier, "第二条")                     # 第二条已经到点
    for _ in range(4):
        clock.advance(1); await sender.run_once()     # 第 1–4 秒
    assert [(i, t - start) for i, t in ch.attempts] == [(1, 0)]     # 第一条没被提前重试，第二条跟着等
    clock.advance(1); await sender.run_once()         # 第 5 秒：第一条到点，重试
    assert [(i, t - start) for i, t in ch.attempts] == [(1, 0), (1, 5)]

async def test_sent_once_after_crash_between_send_and_ack(env, monkeypatch):
    notifier, store, sender, ch, clock, *_ = env
    await say(notifier, "hello")
    real = store.mark_sent
    def crash(*a, **kw):
        monkeypatch.setattr(store, "mark_sent", real); raise RuntimeError("crash before ack")
    monkeypatch.setattr(store, "mark_sent", crash)
    with pytest.raises(RuntimeError):
        await sender.run_once()
    await sender.run_once()                      # "重启"后再发，用的还是同一个 outbox.id
    assert ch.visible == ["hello"] and len(ch.attempts) == 2

async def test_lost_ack_then_two_hours_down_is_not_sent_twice(env):
    notifier, store, sender, ch, clock, *_ = env
    await say(notifier, "只能出现一次"); ch.lose_reply_ids = {1}
    await sender.run_once()                               # 飞书其实收到了，回执丢了
    assert ch.visible == ["只能出现一次"] and len(store.pending_groups("feishu")) == 1
    clock.advance(2 * 3600); await sender.run_once()      # 停了两小时，飞书已经不按编号去重了
    assert ch.visible == ["只能出现一次"] and ch.reconciled == [1]
    assert store.pending_groups("feishu") == []            # 查到已经发出，记成已发，没有再发

async def test_truly_unsent_after_two_hours_is_sent_once(env):
    notifier, store, sender, ch, clock, *_ = env
    await say(notifier, "迟到的"); ch.down_until = clock() + 10
    await sender.run_once()
    assert ch.visible == []
    clock.advance(2 * 3600); await sender.run_once()
    assert ch.visible == ["迟到的"] and ch.reconciled == [1] and store.pending_groups("feishu") == []

async def test_time_spent_on_earlier_items_never_changes_uuid_without_reconcile(env):
    """第十七轮审阅：这一轮开头还不用核对，轮到它时已经过了 50 分钟，也必须先核对，不能直接换编号再发。"""
    notifier, store, sender, ch, clock, *_ = env
    await say(notifier, "第一条", task="t1"); await say(notifier, "第二条", task="t2")
    ch.fail_ids = {1}; ch.lose_reply_ids = {2}
    await sender.run_once()                         # 第一条被拒；第二条飞书收到了、回执丢了
    assert ch.visible == ["第二条"]
    clock.advance(2999); ch.fail_ids = set()
    real = ch.deliver
    async def slow(item):
        r = await real(item); clock.advance(10); return r     # 发第一条用了 10 秒，轮到第二条时已过 50 分钟
    ch.deliver = slow
    await sender.run_once()
    assert ch.visible == ["第二条", "第一条"]         # 第二条没有再出现一次
    assert ch.reconciled == [2] and store.pending_groups("feishu") == []
    assert ch.uuids == ["2", "1"]                   # 只用过存下的编号，没有出现 "2-1"

async def test_uuid_changes_only_after_reconcile_says_not_sent(env):
    notifier, store, sender, ch, clock, *_ = env
    await say(notifier, "迟到的"); ch.down_until = clock() + 10
    await sender.run_once()                          # 断网：用了编号 "1"，没发出去
    clock.advance(3001); await sender.run_once()     # 过了期限：先核对，确认没有，才换编号
    assert ch.reconciled == [1] and ch.uuids == ["1-1"] and ch.visible == ["迟到的"]

async def test_cannot_reconcile_means_wait_not_resend(env):
    notifier, store, sender, ch, clock, *_ = env
    await say(notifier, "x"); ch.lose_reply_ids = {1}
    await sender.run_once()
    clock.advance(2 * 3600); ch.reconcile_down = True
    await sender.run_once()
    assert len(ch.attempts) == 1 and len(store.pending_groups("feishu")) == 1     # 查不了就不发，等下次
    ch.reconcile_down = False; clock.advance(10); await sender.run_once()
    assert ch.visible == ["x"] and len(ch.attempts) == 1 and store.pending_groups("feishu") == []

async def test_sent_mark_and_on_sent_commit_together(conn):
    clock = FakeClock(); ch = FakeChannel(clock)
    async def push(*a): pass
    n = Notifier(conn, lambda: ["feishu"], push, clock=clock); store = OutboxStore(conn, clock=clock)
    await n.say("t1", OutgoingKind.TEXT, {"text": "x"})
    def crash(item, ext): raise RuntimeError("crash while recording the card's message id")
    with pytest.raises(RuntimeError):
        await OutboxSender(ch, store, lambda i: True, on_sent=crash, clock=clock).run_once()
    assert len(store.pending_groups("feishu")) == 1        # "已发出"也一起作废了，下次重发，靠编号去重
    await OutboxSender(ch, store, lambda i: True, clock=clock).run_once()
    assert ch.visible == ["x"] and store.pending_groups("feishu") == []

async def test_disable_channel_voids_pending_client_unaffected(env):
    notifier, store, sender, ch, clock, pushed, channels, conn = env
    await say(notifier, "a"); await say(notifier, "b")
    assert store.void_channel("feishu", "channel_disabled") == 2
    assert conn.execute("SELECT DISTINCT status, void_reason FROM outbox").fetchall() == [("void", "channel_disabled")]
    assert conn.execute("SELECT count(*) FROM outgoing").fetchone()[0] == 2
    channels.clear(); await say(notifier, "c")
    assert conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 2

async def test_three_failures_flag_problem_and_unblock_next(env):
    notifier, store, sender, ch, clock, *_ = env
    await say(notifier, "bad"); await say(notifier, "good"); ch.fail_ids = {1}
    for _ in range(3):
        await sender.run_once(); clock.t = store.pending_groups("feishu")[0][0].next_attempt_at
    assert store.channel_problem("feishu")["text_key"] == "health.outbox_failing"
    assert ch.visible == ["good"]

async def test_problem_stays_while_head_still_failing(env):
    notifier, store, sender, ch, clock, *_ = env
    await say(notifier, "bad"); await say(notifier, "good"); ch.fail_ids = {1}
    for _ in range(3):
        await sender.run_once(); clock.t = store.pending_groups("feishu")[0][0].next_attempt_at
    assert ch.visible == ["good"]
    assert store.channel_problem("feishu") is not None        # "good" 发成功了，"bad" 还没解决，告警还在
    ch.fail_ids = set(); await sender.run_once()               # "bad" 到点重试，这次成了
    assert ch.visible == ["good", "bad"] and store.channel_problem("feishu") is None

async def test_announced_item_has_timeline_shape(env):
    from megent.chat_items import ITEM_KEYS
    notifier, store, sender, ch, clock, pushed, channels, conn = env
    await notifier.say("t1", OutgoingKind.TEXT, {"text_key": "health.ok", "params": {}})
    item = pushed[0][1]["item"]
    assert set(item) == {*ITEM_KEYS, "conversation"} and item["who"] == "it" and item["text"] == "一切正常" and item["card"] is None
    assert item["conversation"] == "general"                             # 第 3 版：推送带所属对话（t1 不是任务）
    await notifier.say("t1", OutgoingKind.CARD_UPDATE, {"card_id": "c_1", "text_key": "card.resolved_in.client"})
    assert [m for m, _ in pushed].count("chat.appended") == 1            # 改卡片的那条不上时间线

async def test_outgoing_body_redacted(env):
    notifier, store, sender, ch, clock, pushed, channels, conn = env
    key = "sk-ant-api03-" + "o" * 40
    await notifier.say("t1", OutgoingKind.TEXT, {"text": f"你的 key 是 {key}"})
    assert key not in conn.execute("SELECT body FROM outgoing").fetchone()[0]
    assert key not in str(pushed)

async def test_enqueue_joins_caller_transaction(env):
    notifier, store, sender, ch, clock, pushed, channels, conn = env
    from megent.db import transaction
    with pytest.raises(RuntimeError):
        with transaction(conn):
            notifier.enqueue("t1", OutgoingKind.TEXT, {"text": "x"})
            raise RuntimeError("crash before commit")
    assert conn.execute("SELECT count(*) FROM outgoing").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0
    assert pushed == []

async def test_card_no_longer_open_is_voided(conn):
    clock = FakeClock(); ch = FakeChannel(clock)
    async def push(*a): pass
    n = Notifier(conn, lambda: ["feishu"], push, clock=clock); store = OutboxStore(conn, clock=clock)
    await n.say("t1", OutgoingKind.CARD, {"card_id": "c_1"})
    await OutboxSender(ch, store, lambda item: False, clock=clock).run_once()
    assert ch.attempts == [] and ch.reconciled == []          # 从没发过的：不用查，直接作废
    assert conn.execute("SELECT status, void_reason FROM outbox").fetchone() == ("void", "card_no_longer_open")

async def test_closed_card_with_unclear_send_is_reconciled(conn):
    clock = FakeClock(); ch = FakeChannel(clock); got = []
    async def push(*a): pass
    n = Notifier(conn, lambda: ["feishu"], push, clock=clock); store = OutboxStore(conn, clock=clock)
    await n.say("t1", OutgoingKind.CARD, {"card_id": "c_1"})
    still_open = {"v": True}
    sender = OutboxSender(ch, store, lambda item: still_open["v"], on_sent=lambda item, ext: got.append(ext), clock=clock)
    ch.lose_reply_ids = {1}
    await sender.run_once()                          # 飞书收到了卡，回执丢了
    still_open["v"] = False                           # 这时 Alex 在客户端答了这张卡
    clock.advance(10); await sender.run_once()
    assert ch.reconciled == [1] and got == ["om_1"]   # 查到了飞书上那张卡，登记了编号（卡片服务据此补更新）
    assert conn.execute("SELECT status FROM outbox WHERE id=1").fetchone()[0] == "sent" and len(ch.attempts) == 1

async def test_closed_card_confirmed_unsent_is_voided(conn):
    clock = FakeClock(); ch = FakeChannel(clock)
    async def push(*a): pass
    n = Notifier(conn, lambda: ["feishu"], push, clock=clock); store = OutboxStore(conn, clock=clock)
    await n.say("t1", OutgoingKind.CARD, {"card_id": "c_1"})
    still_open = {"v": True}
    sender = OutboxSender(ch, store, lambda item: still_open["v"], clock=clock)
    ch.down_until = clock() + 1
    await sender.run_once()                          # 试过一次，网络不通，其实没发出去
    still_open["v"] = False
    clock.advance(10); await sender.run_once()
    assert ch.reconciled == [1] and len(ch.attempts) == 1
    assert conn.execute("SELECT status, void_reason FROM outbox WHERE id=1").fetchone() == ("void", "card_no_longer_open")

async def test_permanent_failure_voids_target_gone(env):
    notifier, store, sender, ch, clock, pushed, channels, conn = env
    await say(notifier, "x"); ch.permanent_ids = {1}
    await sender.run_once()
    assert conn.execute("SELECT status, void_reason FROM outbox").fetchone() == ("void", "target_gone")

async def test_on_sent_receives_external_id(conn):
    clock = FakeClock(); ch = FakeChannel(clock); got = []
    async def push(*a): pass
    n = Notifier(conn, lambda: ["feishu"], push, clock=clock)
    await n.say("t1", OutgoingKind.TEXT, {"text": "x"})
    await OutboxSender(ch, OutboxStore(conn, clock=clock), lambda i: True,
                       on_sent=lambda item, ext: got.append(ext), clock=clock).run_once()
    assert got == ["om_1"]

async def test_payload_saved_once_and_external_ids_claimed(env):
    notifier, store, sender, ch, clock, pushed, channels, conn = env
    await say(notifier, "x")
    first = {"msg_type": "text", "content": {"text": "x"}}
    assert store.save_payload(1, first) == first
    assert store.save_payload(1, {"msg_type": "text", "content": {"text": "changed"}}) == first   # 定下来就不再改
    assert head_payload(store) == first
    assert store.is_claimed("feishu", "om_1") is False
    await sender.run_once()
    assert store.is_claimed("feishu", "om_1") is True and store.is_claimed("feishu", "om_2") is False

def head_payload(store):
    return store.pending_groups("feishu")[0][0].sent_payload

async def test_run_forever_survives_unexpected_errors(env, monkeypatch):
    import asyncio
    notifier, store, sender, ch, clock, *_ = env
    slept = []
    async def fake_sleep(s):
        slept.append(s); await asyncio.sleep(0)
    s2 = OutboxSender(ch, store, lambda item: True, clock=clock, sleep=fake_sleep)
    real, calls = s2.run_once, {"n": 0}
    async def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("a bug in a channel")
        return await real()
    monkeypatch.setattr(s2, "run_once", flaky)
    await say(notifier, "x")
    loop = asyncio.create_task(s2.run_forever(asyncio.Event(), poll_s=0.01))
    for _ in range(200):
        if ch.visible:
            break
        await asyncio.sleep(0.01)
    loop.cancel()
    assert ch.visible == ["x"] and calls["n"] >= 2 and slept[0] == BACKOFF[0]   # 出错后按退避等一下，接着发

async def test_announce_never_raises_or_hangs_when_push_breaks(conn):
    async def broken(method, params): raise ConnectionResetError("client gone")
    n = Notifier(conn, lambda: ["feishu"], broken, clock=FakeClock(), push_timeout_s=0.2)
    oid = await n.say("t1", OutgoingKind.TEXT, {"text": "x"})                  # 不抛
    assert oid and n.wakeup.is_set()                                            # 发件箱照样被叫醒
    async def hang(method, params): await asyncio.Event().wait()
    n.push = hang
    t0 = time.monotonic()
    await n.say("t1", OutgoingKind.TEXT, {"text": "y"})
    assert time.monotonic() - t0 < 1.0                                           # 客户端卡住不读：到点就走
    assert conn.execute("SELECT count(*) FROM outgoing").fetchone()[0] == 2     # 两条都在库里
