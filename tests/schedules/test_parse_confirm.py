import asyncio
import json
from datetime import datetime
from zoneinfo import ZoneInfo
import pytest
from megent.cards import CardService
from megent.harness.budget import Budget
from megent.outbox import Notifier, render_text
from megent.schedules.parse import parse_schedule
from megent.schedules.rules import describe, next_due, runs_in
from megent.schedules.store import ScheduleStore
from megent.tools.registry import TOOL_GROUPS
from tests.fakes import FakeBg

TZ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 11, 14, 10, 0, tzinfo=TZ)              # 周六

def test_next_due_rules():
    assert next_due({"type": "weekly", "days": [0], "time": "08:00"}, NOW) == datetime(2026, 11, 16, 8, 0, tzinfo=TZ)
    assert next_due({"type": "weekdays", "time": "08:00"}, NOW) == datetime(2026, 11, 16, 8, 0, tzinfo=TZ)
    assert next_due({"type": "daily", "time": "09:00"}, NOW) == datetime(2026, 11, 15, 9, 0, tzinfo=TZ)
    assert next_due({"type": "monthly", "day": 1, "time": "09:00"}, NOW) == datetime(2026, 12, 1, 9, 0, tzinfo=TZ)
    assert next_due({"type": "once", "at": "2026-11-15T15:00"}, NOW) == datetime(2026, 11, 15, 15, 0, tzinfo=TZ)
    assert next_due({"type": "once", "at": "2026-11-13T15:00"}, NOW) is None
    assert runs_in({"type": "weekly", "days": [0], "time": "08:00"}, NOW, 30) == 5
    assert describe({"type": "weekly", "days": [0], "time": "08:00"}) == "每周一 08:00"

async def test_parse_rejects_bad_rule_and_non_schedule():
    bg = FakeBg([{"is_schedule": False}])
    assert await parse_schedule(bg, "我明天去开会", NOW) is None
    bg = FakeBg([{"is_schedule": True, "kind": "task", "rule": {"type": "monthly", "day": 31, "time": "09:00"},
                  "task_text": "x", "drawer_hint": None}])
    assert await parse_schedule(bg, "每月31号", NOW) is None

@pytest.fixture
def store(conn, settings, tasks, monkeypatch):
    monkeypatch.setattr("megent.schedules.rules.local_tz", lambda: TZ)
    async def push(m, p): pass
    n = Notifier(conn, lambda: [], push)
    cards = CardService(conn, n, push)
    return ScheduleStore(conn, settings, cards, n, Budget(conn, settings), tasks, clock=lambda: NOW.timestamp()), cards, conn

PARSED = {"is_schedule": True, "kind": "task", "rule": {"type": "weekly", "days": [0], "time": "08:00"},
          "task_text": "把上周审计相关的邮件总结发我", "drawer_hint": "work"}

async def test_confirm_card_shows_time_drawer_and_costs_and_waits(store):
    s, cards, conn = store
    sid = await s.propose("每周一早上 8 点，把上周审计相关的邮件总结发我", 1, PARSED)
    card = cards.open_cards()[0]
    text = render_text(card.prompt)
    assert "每周一 08:00" in text and "工作" in text and "估计每次" in text and "每月" in text and "（估算）" in text
    assert conn.execute("SELECT status, next_due_at FROM schedules WHERE id=?", (sid,)).fetchone() == ("pending", None)
    await cards.answer(card.id, "confirm", "feishu")
    st, due = conn.execute("SELECT status, next_due_at FROM schedules WHERE id=?", (sid,)).fetchone()
    assert st == "active" and due == datetime(2026, 11, 16, 8, 0, tzinfo=TZ).timestamp()

async def test_reminder_card_says_no_cost(store):
    s, cards, conn = store
    await s.propose("明天下午3点提醒我交报告", 2, {"is_schedule": True, "kind": "reminder",
                    "rule": {"type": "once", "at": "2026-11-15T15:00"}, "task_text": "交报告", "drawer_hint": None})
    assert "只是提醒" in render_text(cards.open_cards()[0].prompt)

TUE = {**PARSED, "rule": {"type": "weekly", "days": [1], "time": "08:00"}}
WED = {**PARSED, "rule": {"type": "weekly", "days": [2], "time": "08:00"}}

def card_of(conn, sid):
    return conn.execute("SELECT card_id FROM schedules WHERE id=?", (sid,)).fetchone()[0]

async def test_edit_changes_the_same_schedule_after_confirm(store):
    s, cards, conn = store
    old = await s.propose("每周一早上 8 点……", 1, PARSED)
    await cards.answer(cards.open_cards()[0].id, "confirm", "client")
    new = await s.propose("改成每周二", 3, TUE, replaces=old)
    assert conn.execute("SELECT status, rule FROM schedules WHERE id=?", (old,)).fetchone()[0] == "active"   # 没确认前旧的照旧
    await cards.answer(card_of(conn, new), "confirm", "client")
    st, rule, rev, due = conn.execute("SELECT status, rule, rev, next_due_at FROM schedules WHERE id=?", (old,)).fetchone()
    assert st == "active" and json.loads(rule)["days"] == [1] and rev == 1          # 编号不变，改的是它本身
    assert due == datetime(2026, 11, 17, 8, 0, tzinfo=TZ).timestamp()
    assert conn.execute("SELECT status FROM schedules WHERE id=?", (new,)).fetchone()[0] == "merged"
    assert conn.execute("SELECT count(*) FROM schedules WHERE status IN ('active', 'paused')").fetchone()[0] == 1

async def test_two_edit_cards_confirmed_in_turn_keep_one_schedule(store):
    """对同一个定时任务先后提了"改周二""改周三"，两张卡依次都点确认：只认先确认的那张，不会变成两个。"""
    s, cards, conn = store
    old = await s.propose("每周一早上 8 点……", 1, PARSED)
    await cards.answer(cards.open_cards()[0].id, "confirm", "client")
    b = await s.propose("改成每周二", 3, TUE, replaces=old)
    c = await s.propose("改成每周三", 4, WED, replaces=old)
    await cards.answer(card_of(conn, b), "confirm", "client")
    await asyncio.sleep(0)
    assert not cards.is_open(card_of(conn, c))                                 # 另一张改的卡作废了
    conn.execute("UPDATE cards SET status='open' WHERE id=?", (card_of(conn, c),))   # 作废没赶上：飞书那边已经点了
    await cards.answer(card_of(conn, c), "confirm", "feishu")
    rows = conn.execute("SELECT id, rule FROM schedules WHERE status IN ('active', 'paused')").fetchall()
    assert len(rows) == 1 and rows[0][0] == old and json.loads(rows[0][1])["days"] == [1]
    assert conn.execute("SELECT status FROM schedules WHERE id=?", (b,)).fetchone()[0] == "merged"
    assert conn.execute("SELECT status FROM schedules WHERE id=?", (c,)).fetchone()[0] == "superseded"
    assert conn.execute("SELECT rev FROM schedules WHERE id=?", (old,)).fetchone()[0] == 1

async def test_confirm_old_edit_card_after_delete_changes_nothing(store):
    """原来的定时任务删了以后，再点之前那张修改卡：不能把它"改"活过来。"""
    s, cards, conn = store
    old = await s.propose("每周一早上 8 点……", 1, PARSED)
    await cards.answer(cards.open_cards()[0].id, "confirm", "client")
    b = await s.propose("改成每周二", 3, TUE, replaces=old)
    await s.delete(old)
    assert not cards.is_open(card_of(conn, b))
    conn.execute("UPDATE cards SET status='open' WHERE id=?", (card_of(conn, b),))
    await cards.answer(card_of(conn, b), "confirm", "client")
    assert conn.execute("SELECT count(*) FROM schedules WHERE status IN ('active', 'paused')").fetchone()[0] == 0
    assert conn.execute("SELECT status FROM schedules WHERE id=?", (old,)).fetchone()[0] == "deleted"
    assert conn.execute("SELECT status FROM schedules WHERE id=?", (b,)).fetchone()[0] == "superseded"

async def test_once_that_passes_before_confirm_is_expired_not_active(harness2_sched):
    """14:59 出卡"15:00 提醒"，15:01 才点确认：不能变成 active 却永远不到点。"""
    h = harness2_sched
    h.clock.t = datetime(2026, 11, 15, 14, 59, tzinfo=TZ).timestamp()
    h.bg.outputs = [{"is_schedule": True, "kind": "reminder", "rule": {"type": "once", "at": "2026-11-15T15:00"},
                     "task_text": "交报告", "drawer_hint": None}]
    await h.say("明天下午3点提醒我交报告")
    h.clock.t = datetime(2026, 11, 15, 15, 1, tzinfo=TZ).timestamp()
    await h.cards.answer(h.cards.open_cards()[0].id, "confirm", "client")
    assert h.conn.execute("SELECT status, next_due_at FROM schedules").fetchone() == ("expired", None)
    assert "已经过了" in render_text([i for i in h.outgoing if i.get("body")][-1]["body"])
    assert h.conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0

def test_text_from_mail_never_creates_schedule():
    """agent 没有建定时任务的工具；能建的只有 HarnessCommands（只收你在客户端、渠道里说的话）。"""
    assert not [n for g in TOOL_GROUPS.values() for n in g if "chedule" in n]

async def test_router_sends_cue_through_parse_or_back_to_routing(harness2_sched):
    h = harness2_sched
    h.bg.outputs = [PARSED]
    await h.say("每周一早上 8 点，把上周审计相关的邮件总结发我")
    assert h.conn.execute("SELECT count(*) FROM schedules WHERE status='pending'").fetchone()[0] == 1
    h.bg.outputs = [{"is_schedule": False}]
    await h.say("明天下午把报告改短一点")
    assert h.conn.execute("SELECT title FROM tasks ORDER BY created_at DESC, rowid DESC").fetchone()[0].startswith("明天下午")
