import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo
import pytest
from megent.db import transaction
from megent.harness import limits
from megent.outbox import Notifier, OutboxStore
from megent.schedules.quiet import hold_for, quiet_end
from megent.tasks.store import Origin

TZ = ZoneInfo("Asia/Shanghai")

@pytest.fixture(autouse=True)
def shanghai_local_time(monkeypatch):
    monkeypatch.setattr("megent.schedules.quiet.local_tz", lambda: TZ)

def at(h, m=0, d=16):
    return datetime(2026, 11, d, h, m, tzinfo=TZ)

def test_quiet_window_across_midnight(settings):
    assert quiet_end(settings, at(23, 30)) == at(7, 0, d=17)
    assert quiet_end(settings, at(6, 59)) == at(7, 0)
    assert quiet_end(settings, at(7, 0)) is None and quiet_end(settings, at(12)) is None
    settings.set("quiet.hours", {"start": "08:00", "end": "08:00"})
    assert quiet_end(settings, at(23, 30)) is None


def test_quiet_window_within_the_same_day(settings):
    settings.set("quiet.hours", {"start": "08:00", "end": "09:00"})
    assert quiet_end(settings, at(7, 59)) is None
    assert quiet_end(settings, at(8)) == at(9)
    assert quiet_end(settings, at(8, 59)) == at(9)
    assert quiet_end(settings, at(9)) is None


def test_hold_only_for_scheduled(conn, settings, tasks, history):
    user = tasks.create(history.new_session("p"), "你派的", "client")
    sch = tasks.create(history.new_session("p"), "定时", "schedule", origin=Origin.SCHEDULED)
    night = at(23, 30).timestamp()
    assert hold_for(conn, settings, user.id, "delivery", night) is None
    assert hold_for(conn, settings, sch.id, "delivery", night) == at(7, 0, d=17).timestamp()
    noon = at(12).timestamp()
    assert hold_for(conn, settings, sch.id, "progress", noon) == noon + limits.SCHEDULED_PROGRESS_DELAY_S
    assert hold_for(conn, settings, sch.id, "delivery", noon) is None
    before_end = at(6, 59).timestamp()
    assert hold_for(conn, settings, sch.id, "progress", before_end) == before_end + limits.SCHEDULED_PROGRESS_DELAY_S

def test_night_reminder_without_task_held_until_quiet_ends(conn, settings):
    """23:30 到点的纯提醒：没有任务编号，也要等到 07:00 才发。"""
    clock = [at(23, 30).timestamp()]
    async def push(m, p): pass
    n = Notifier(conn, lambda: ["feishu"], push, clock=lambda: clock[0])
    n.hold_for = lambda tid, purpose, now, schedule_id=None: hold_for(conn, settings, tid, purpose, now, schedule_id)
    with transaction(conn):
        a = n.enqueue(None, "text", {"text": "提醒：吃药"}, purpose="notice", schedule_id="sc_1")
    store = OutboxStore(conn, clock=lambda: clock[0])
    assert store.pending_groups("feishu") == []
    clock[0] = at(6, 59, d=17).timestamp()
    assert store.pending_groups("feishu") == []
    clock[0] = at(7, 0, d=17).timestamp() + 1
    assert [i.outgoing_id for g in store.pending_groups("feishu") for i in g] == [a]
    assert hold_for(conn, settings, None, "notice", at(23, 30).timestamp()) is None      # 没有来源：照旧放行
    assert hold_for(conn, settings, None, "notice", at(12).timestamp(), "sc_1") is None  # 白天不扣

async def test_client_live_push_waits_for_quiet_hours_and_fires_once(conn, settings, tasks, history):
    """23:30 的定时任务交付：夜里客户端收不到实时推送，07:00 以后恰好一次；打开对话照样看得到（第 23 轮审阅）。"""
    clock = [at(23, 30).timestamp()]
    pushed = []
    async def push(m, p): pushed.append(m)
    sch = tasks.create(history.new_session("p"), "定时", "schedule", origin=Origin.SCHEDULED)
    n = Notifier(conn, lambda: ["feishu"], push, clock=lambda: clock[0])
    n.hold_for = lambda tid, purpose, now, schedule_id=None: hold_for(conn, settings, tid, purpose, now, schedule_id)
    with transaction(conn):
        a = n.enqueue(sch.id, "text", {"text": "交付"}, purpose="delivery")
    await n.announce(a)
    assert await n.push_due() == 0 and pushed == []
    assert conn.execute("SELECT count(*) FROM outgoing WHERE id=?", (a,)).fetchone()[0] == 1   # chat.list 读得到
    clock[0] = at(6, 59, d=17).timestamp()
    assert await n.push_due() == 0 and pushed == []
    clock[0] = at(7, 0, d=17).timestamp() + 1
    n = Notifier(conn, lambda: ["feishu"], push, clock=lambda: clock[0])  # 重启后仍能推送
    assert await n.push_due() == 1 and pushed == ["chat.appended"]
    assert await n.push_due() == 0 and len(pushed) == 1                         # 只推一次
    user = tasks.create(history.new_session("p"), "你派的", "client")
    with transaction(conn):
        b = n.enqueue(user.id, "text", {"text": "马上回你"}, purpose="delivery")
    await n.announce(b)
    assert len(pushed) == 2                                                     # 不受勿扰的照旧当场推

def test_held_rows_not_sent_until_due_and_order_kept(conn, settings, tasks, history):
    clock = [at(23, 30).timestamp()]
    sch = tasks.create(history.new_session("p"), "定时", "schedule", origin=Origin.SCHEDULED)
    async def push(m, p): pass
    n = Notifier(conn, lambda: ["feishu"], push, clock=lambda: clock[0])
    n.hold_for = lambda tid, purpose, now, schedule_id=None: hold_for(conn, settings, tid, purpose, now, schedule_id)
    with transaction(conn):
        a = n.enqueue(sch.id, "text", {"text": "交付"}, purpose="delivery")
    store = OutboxStore(conn, clock=lambda: clock[0])
    assert store.pending_groups("feishu") == []
    clock[0] = at(7, 0, d=17).timestamp() + 1
    groups = store.pending_groups("feishu")
    assert [i.outgoing_id for g in groups for i in g] == [a]

def test_later_unheld_row_waits_behind_held_progress(conn, settings, tasks, history):
    """同一个定时任务：先一条晚发的进度汇报，再一张问题卡。问题卡不能先发（第 23 轮审阅）。"""
    clock = [at(12).timestamp()]
    sch = tasks.create(history.new_session("p"), "定时", "schedule", origin=Origin.SCHEDULED)
    async def push(m, p): pass
    n = Notifier(conn, lambda: ["feishu"], push, clock=lambda: clock[0])
    n.hold_for = lambda tid, purpose, now, schedule_id=None: hold_for(conn, settings, tid, purpose, now, schedule_id)
    with transaction(conn):
        a = n.enqueue(sch.id, "text", {"text": "进度：做了一半"}, purpose="progress")
        b = n.enqueue(sch.id, "text", {"text": "问你一件事"}, purpose="question")
    store = OutboxStore(conn, clock=lambda: clock[0])
    assert store.pending_groups("feishu") == []                                 # b 本身不扣，但排在 a 后面
    clock[0] = at(12).timestamp() + limits.SCHEDULED_PROGRESS_DELAY_S + 1
    assert [[i.outgoing_id for i in g] for g in store.pending_groups("feishu")] == [[a, b]]


async def test_live_push_order_survives_restart_and_late_announce(conn, settings, tasks, history):
    clock = [at(12).timestamp()]
    scheduled = tasks.create(history.new_session("p"), "定时", "schedule", origin=Origin.SCHEDULED)
    pushed = []

    async def push(method, params):
        await asyncio.sleep(0)
        pushed.append(params["item"]["id"])

    notifier = Notifier(conn, lambda: [], push, clock=lambda: clock[0])
    notifier.hold_for = lambda tid, purpose, now, schedule_id=None: hold_for(conn, settings, tid, purpose, now, schedule_id)
    progress = notifier.enqueue(scheduled.id, "text", {"text": "进度"}, purpose="progress")
    question = notifier.enqueue(scheduled.id, "text", {"text": "问题"}, purpose="question")
    await notifier.announce(question)
    assert await notifier.push_due() == 0 and pushed == []
    notifier = Notifier(conn, lambda: [], push, clock=lambda: clock[0])
    clock[0] += limits.SCHEDULED_PROGRESS_DELAY_S
    await asyncio.gather(notifier.push_due(), notifier.announce(question))
    await notifier.announce(progress)
    assert pushed == [progress, question]
    assert await notifier.push_due() == 0


def test_held_reminder_does_not_block_system_notices(conn, settings):
    clock = [at(23, 30).timestamp()]
    async def push(m, p): pass
    n = Notifier(conn, lambda: ["feishu"], push, clock=lambda: clock[0])
    n.hold_for = lambda tid, purpose, now, schedule_id=None: hold_for(conn, settings, tid, purpose, now, schedule_id)
    with transaction(conn):
        n.enqueue(None, "text", {"text": "提醒：吃药"}, purpose="notice", schedule_id="sc_1")
        c = n.enqueue(None, "text", {"text": "本月预算用完了"}, purpose="notice")
    store = OutboxStore(conn, clock=lambda: clock[0])
    assert [[i.outgoing_id for i in g] for g in store.pending_groups("feishu")] == [[c]]


async def test_catch_up_reminder_bypasses_quiet_and_keeps_schedule_id(conn):
    now = at(23, 30).timestamp()
    pushed = []

    async def push(method, params):
        pushed.append((method, params["item"]["id"]))

    notifier = Notifier(conn, lambda: ["feishu"], push, clock=lambda: now)

    def unexpected_hold(*args, **kwargs):
        pytest.fail("manual catch-up should bypass quiet hours")

    notifier.hold_for = unexpected_hold
    oid = notifier.enqueue(None, "text", {"text": "补提醒"}, purpose="notice", schedule_id="sc_1", hold=False)
    await notifier.announce(oid)
    assert pushed == [("chat.appended", oid)]
    assert conn.execute("SELECT schedule_id, push_after FROM outgoing WHERE id=?", (oid,)).fetchone() == ("sc_1", None)
    store = OutboxStore(conn, clock=lambda: now)
    assert [[item.outgoing_id for item in group] for group in store.pending_groups("feishu")] == [[oid]]
