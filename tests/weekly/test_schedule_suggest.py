import json
from datetime import datetime
from zoneinfo import ZoneInfo

from megent.harness.budget import Budget
from megent.schedules.store import ScheduleStore
from tests.weekly.test_reflect import env  # noqa: F401

TZ = ZoneInfo("Asia/Shanghai")


def mk(conn, tasks, history, prof, title, when, origin="user"):
    sid = history.new_session("x")
    from megent.history.store import EntryKind

    history.append(sid, EntryKind.USER_MESSAGE, {"text": title}, role="user")
    t = tasks.create(sid, title, "client")
    conn.execute(
        "UPDATE tasks SET created_at=?, origin=? WHERE id=?",
        (when.astimezone(ZoneInfo("UTC")).isoformat().replace("+00:00", "Z"), origin, t.id),
    )
    prof[t.id] = {
        "task_type": "email",
        "purpose": "report",
        "recipient": "boss@x.com",
        "recipient_category": "上级",
        "language": "zh",
    }
    return t.id


async def test_three_mondays_in_a_row_suggest(env, tasks, history):
    build, ev, cards, memory, draft_of, conn, sk = env
    prof = {}
    for d in (2, 9, 16):
        mk(conn, tasks, history, prof, f"写周报 11/{d}", datetime(2026, 11, d, 9, 20, tzinfo=TZ))
    r = build([])
    r._profiles = prof.get
    assert r.suggest_schedules("personal", datetime(2026, 11, 22, 20, 0, tzinfo=TZ).timestamp()) == 1
    data = json.loads(conn.execute("SELECT data FROM weekly_cards WHERE kind='schedule_suggest'").fetchone()[0])
    assert data["weekday"] == 0 and data["time"] == "09:00" and data["what"] == "写周报 11/16"


async def test_gap_week_or_scheduled_runs_do_not_count(env, tasks, history):
    build, ev, cards, memory, draft_of, conn, sk = env
    prof = {}
    mk(conn, tasks, history, prof, "写周报", datetime(2026, 11, 2, 9, 0, tzinfo=TZ))
    mk(conn, tasks, history, prof, "写周报", datetime(2026, 11, 16, 9, 0, tzinfo=TZ))
    mk(conn, tasks, history, prof, "写周报", datetime(2026, 11, 9, 9, 0, tzinfo=TZ), origin="scheduled")
    r = build([])
    r._profiles = prof.get
    assert r.suggest_schedules("personal", datetime(2026, 11, 22, 20, 0, tzinfo=TZ).timestamp()) == 0


async def test_accept_goes_through_schedule_confirm_card(env, tasks, history, settings):
    from megent.weekly.summary import show_cards

    build, ev, cards, memory, draft_of, conn, sk = env
    prof = {}
    for d in (2, 9, 16):
        mk(conn, tasks, history, prof, f"写周报 11/{d}", datetime(2026, 11, d, 9, 20, tzinfo=TZ))
    now_ts = datetime(2026, 11, 22, 20, 0, tzinfo=TZ).timestamp()
    r = build([])
    r._profiles = prof.get
    r._schedules = ScheduleStore(conn, settings, cards, cards.notifier, Budget(conn, settings), tasks, clock=lambda: now_ts)
    assert r.suggest_schedules("personal", now_ts) == 1
    [cid] = await show_cards(conn, cards, notifier=None, run_id=1, drawer="personal")
    await cards.answer(cid, "accept", "client")
    assert conn.execute("SELECT status, drawer, task_text FROM schedules").fetchall() == [
        ("pending", "personal", "写周报 11/16")
    ]
    confirm_cards = [c for c in cards.open_cards() if c.kind == "schedule_confirm"]
    assert len(confirm_cards) == 1
