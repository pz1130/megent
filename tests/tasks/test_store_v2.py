# tests/tasks/test_store_v2.py
import time
import pytest
from megent.tasks.store import IllegalTransition, Origin, TaskState as S

def make(tasks, history, title="审计邮件", **kw):
    return tasks.create(history.new_session("pending"), title, "client", **kw)

def test_new_columns_defaults(tasks, history):
    t = make(tasks, history)
    assert t.origin is Origin.USER and t.resume_priority == 0 and t.caps == {}
    assert t.paused_from is None and t.pause_by is None and t.prompt_version == "stage0-1"
    s = make(tasks, history, origin=Origin.SCHEDULED, schedule_id="sc_1", caps={"cost": 5, "minutes": 10, "tool_calls": 50})
    assert s.origin is Origin.SCHEDULED and s.schedule_id == "sc_1" and s.caps["cost"] == 5

def test_schedule_of_follows_the_chain(tasks, history, conn):
    from megent.tasks.store import schedule_of
    a = make(tasks, history, origin=Origin.SCHEDULED, schedule_id="sc_1")
    b = make(tasks, history, origin=Origin.FOLLOWUP, follows_task=a.id)
    c = make(tasks, history, origin=Origin.FOLLOWUP, follows_task=b.id)
    plain = make(tasks, history)
    assert b.schedule_id is None                                       # 接着做的不继承这一列
    assert [schedule_of(conn, t.id) for t in (a, b, c, plain)] == ["sc_1", "sc_1", "sc_1", None]

def test_pause_records_who_and_from_and_unpause_restores(tasks, history):
    t = make(tasks, history)
    tasks.transition(t.id, S.RUNNING, "start")
    assert tasks.pause(t.id, "user", "user") is True
    p = tasks.get(t.id)
    assert p.state is S.PAUSED and p.paused_from is S.RUNNING and p.pause_by == "user"
    assert tasks.unpause(t.id) is S.QUEUED
    q = tasks.get(t.id)
    assert q.state is S.QUEUED and q.resume_priority == 2 and q.pause_by is None and q.paused_from is None

def test_paused_waiting_task_goes_back_to_waiting(tasks, history):
    t = make(tasks, history)
    tasks.transition(t.id, S.RUNNING, "start")
    tasks.park(t.id, S.WAITING_ANSWER, "parked_question")
    tasks.pause(t.id, "user", "pause_all")
    assert tasks.unpause(t.id) is S.WAITING_ANSWER

def test_user_pause_overrides_system_not_the_other_way(tasks, history):
    t = make(tasks, history)
    tasks.pause(t.id, "system", "budget_exhausted")
    assert tasks.pause(t.id, "user", "user") is True
    assert tasks.get(t.id).pause_by == "user"
    assert tasks.pause(t.id, "system", "cap_cost") is False
    assert tasks.get(t.id).pause_reason == "user"

def test_terminal_cannot_pause_and_unpause_of_unpaused_is_none(tasks, history):
    t = make(tasks, history)
    assert tasks.unpause(t.id) is None
    tasks.transition(t.id, S.CANCELLED, "x")
    assert tasks.pause(t.id, "user", "user") is False

def test_paused_lease_still_valid_until_invalidated(tasks, history):
    t = make(tasks, history)
    tasks.transition(t.id, S.RUNNING, "start")
    lease = tasks.issue_lease(t.id)
    tasks.pause(t.id, "user", "user")
    tasks.validate(lease)                      # 正在做的这一步要能做完

def test_park_invalidates_lease(tasks, history):
    from megent.tasks.store import StaleLease
    t = make(tasks, history)
    tasks.transition(t.id, S.RUNNING, "start")
    lease = tasks.issue_lease(t.id)
    tasks.park(t.id, S.QUEUED, "restart")
    with pytest.raises(StaleLease):
        tasks.validate(lease)
    with pytest.raises(IllegalTransition):
        tasks.park(t.id, S.WAITING_ANSWER, "x")            # 只有 RUNNING 能停步

def test_queue_order_priority_then_user_before_scheduled(tasks, history):
    a = make(tasks, history, "定时", origin=Origin.SCHEDULED)
    b = make(tasks, history, "你派的")
    c = make(tasks, history, "回答后接着做")
    tasks.set_priority(c.id, 1)
    assert [x.id for x in tasks.queued()] == [c.id, b.id, a.id]

def test_find_by_name_only_live_tasks(tasks, history):
    a = make(tasks, history, "审计邮件总结")
    b = make(tasks, history, "审计底稿")
    tasks.transition(b.id, S.CANCELLED, "x")
    make(tasks, history, "周末买菜")
    assert [t.id for t in tasks.find_by_name(" 审计 ")] == [a.id]

def test_runs_and_seconds(tasks, history, monkeypatch):
    t = make(tasks, history)
    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    r = tasks.start_run(t.id, 1, "work")
    now[0] = 1030.0
    tasks.end_run(r, "paused")
    tasks.start_run(t.id, 2, "reserved")
    now[0] = 1040.0
    assert tasks.run_seconds(t.id) == pytest.approx(40.0)

def test_close_open_runs(tasks, history, conn, monkeypatch):
    t = make(tasks, history)
    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    r = tasks.start_run(t.id, 1, "work")
    now[0] = 1010.0
    tasks.touch_run(r)
    now[0] = 5000.0
    assert tasks.close_open_runs("crash", at_last_seen=True) == 1
    assert tasks.run_seconds(t.id) == pytest.approx(10.0)
    tasks.start_run(t.id, 2, "work")
    now[0] = 5005.0
    assert tasks.close_open_runs("shutdown", at_last_seen=False) == 1
    assert tasks.close_open_runs("x", at_last_seen=False) == 0
