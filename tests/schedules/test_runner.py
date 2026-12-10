import json
from datetime import datetime
from zoneinfo import ZoneInfo
import pytest
from megent.history.store import EntryKind as K
from megent.outbox import render_text
from megent.tasks.store import Origin, TaskState as S

TZ = ZoneInfo("Asia/Shanghai")

def ts(*a):
    return datetime(*a, tzinfo=TZ).timestamp()

WEEKLY_MON = '{"type":"weekly","days":[0],"time":"08:00"}'

def make(conn, sid="sc_1", kind="task", due=None, status="active", text="把上周审计相关的邮件总结发我", rule=WEEKLY_MON):
    conn.execute("INSERT INTO schedules (id, drawer, text, task_text, kind, rule, status, next_due_at, created_entry_id,"
                 " created_at, updated_at) VALUES (?, 'work', ?, ?, ?, ?, ?, ?, 1, 'x', 'x')",
                 (sid, "每周一早上 8 点，" + text, text, kind, rule, status, due))

async def test_due_run_starts_task_with_words_summary_and_notes(sched_env):
    h = sched_env
    make(h.conn, due=ts(2026, 11, 16, 8, 0))
    h.clock.t = ts(2026, 11, 16, 8, 0, 30)
    [tid] = await h.runner.tick()
    t = h.tasks.get(tid)
    assert t.origin is Origin.SCHEDULED and t.schedule_id == "sc_1" and t.drawer.value == "work"
    path = h.history.path_to_root(t.session_id)
    assert path[0].kind is K.USER_MESSAGE and path[0].channel == "schedule"
    assert path[1].kind is K.SYSTEM_NOTE and "（第一次）" in path[1].content["text"]
    assert h.conn.execute("SELECT next_due_at FROM schedules").fetchone()[0] == ts(2026, 11, 23, 8, 0)

async def test_missed_runs_are_reported_not_run(sched_env):
    h = sched_env
    make(h.conn, due=ts(2026, 11, 9, 8, 0))
    h.clock.t = ts(2026, 11, 17, 9, 0)                      # 关机了一周多
    assert await h.runner.tick() == []
    assert [r[0] for r in h.conn.execute("SELECT status FROM schedule_runs ORDER BY due_at")] == ["missed", "missed"]
    assert await h.runner.tell_missed() == 2
    text = [render_text(i["body"]) for i in h.outgoing if i.get("body")][-1]
    assert "错过了" in text and "补第 N 个定时任务" in text
    assert await h.runner.tell_missed() == 0

async def test_missed_notice_survives_crash_around_enqueue(sched_env, monkeypatch):
    """入队失败（进程在这之前退出）：不能已经记成"告诉过"；提交以后、叫醒之前退出：消息已经在库里，重启照发。"""
    h = sched_env
    make(h.conn, due=ts(2026, 11, 9, 8, 0))
    h.clock.t = ts(2026, 11, 10, 9, 0)
    await h.runner.tick()
    n_out = h.conn.execute("SELECT count(*) FROM outgoing").fetchone()[0]
    def boom(*a, **kw):
        raise RuntimeError("进程退出")
    with monkeypatch.context() as m:
        m.setattr(h.notifier, "enqueue", boom)
        with pytest.raises(RuntimeError):
            await h.runner.tell_missed()
    assert h.conn.execute("SELECT told FROM schedule_runs").fetchone()[0] == 0
    assert h.conn.execute("SELECT count(*) FROM numbered_lists WHERE kind='missed'").fetchone()[0] == 0
    assert h.conn.execute("SELECT count(*) FROM outgoing").fetchone()[0] == n_out
    async def dies(oid):
        raise RuntimeError("进程退出")
    with monkeypatch.context() as m:
        m.setattr(h.notifier, "announce", dies)
        with pytest.raises(RuntimeError):
            await h.runner.tell_missed()                                    # 重启后再告诉一次，这次在叫醒前退出
    body = h.conn.execute("SELECT body FROM outgoing ORDER BY id DESC LIMIT 1").fetchone()[0]
    assert "错过了" in render_text(json.loads(body))
    assert h.conn.execute("SELECT told FROM schedule_runs").fetchone()[0] == 1
    assert h.conn.execute("SELECT count(*) FROM numbered_lists WHERE kind='missed'").fetchone()[0] == 1
    assert await h.runner.tell_missed() == 0                                 # 不重复告诉

async def test_paused_all_at_due_time_is_missed(sched_env, settings):
    h = sched_env
    make(h.conn, due=ts(2026, 11, 16, 8, 0))
    settings.set("system.paused_all", {"by": "user", "reason": "pause_all", "at": "x"})
    h.clock.t = ts(2026, 11, 16, 8, 0, 10)
    assert await h.runner.tick() == []
    assert h.conn.execute("SELECT status FROM schedule_runs").fetchone()[0] == "missed"

async def test_missed_while_paused_all_is_told_on_continue_all(sched_env, conn, tasks, settings):
    """全部暂停期间到点的记成 missed；你说"继续"时（不用等重启）告诉你（第 22 轮审阅）。"""
    from megent.harness.pause import PauseService
    h = sched_env
    pause = PauseService(conn, tasks, settings, h.notifier, wake=h.wakeup.set)
    pause.after_continue_all = h.runner.tell_missed
    make(h.conn, due=ts(2026, 11, 16, 8, 0))
    await pause.pause_all()
    h.clock.t = ts(2026, 11, 16, 8, 0, 10)
    await h.runner.tick()
    assert h.conn.execute("SELECT status, told FROM schedule_runs").fetchone() == ("missed", 0)
    await pause.continue_all()
    assert h.conn.execute("SELECT told FROM schedule_runs").fetchone()[0] == 1
    assert "第 1 个" in render_text([i for i in h.outgoing if i.get("body")][-1]["body"])

async def test_reminder_enqueue_and_reminded_are_one_transaction(sched_env, monkeypatch, settings, tasks, history):
    """提醒入队和记 reminded 之间进程退出：要么都没有（重启后照常提醒一次），要么都有（重启后不再发第二条）。第 23 轮审阅。"""
    from megent.schedules.runner import ScheduleRunner
    h = sched_env
    make(h.conn, kind="reminder", due=ts(2026, 11, 16, 12, 0), text="交水费")
    h.clock.t = ts(2026, 11, 16, 12, 0, 5)
    real = h.notifier.enqueue
    def enqueue_then_die(*a, **kw):
        real(*a, **kw)
        raise RuntimeError("进程在这里退出")
    monkeypatch.setattr(h.notifier, "enqueue", enqueue_then_die)
    with pytest.raises(RuntimeError):
        await h.runner.tick()
    count = lambda sql: h.conn.execute(sql).fetchone()[0]
    assert count("SELECT count(*) FROM outgoing WHERE schedule_id='sc_1'") == 0          # 一起回滚了
    assert count("SELECT count(*) FROM schedule_runs") == 0
    monkeypatch.setattr(h.notifier, "enqueue", real)
    announced = []
    async def announce_then_die(oid):
        announced.append(oid)                                                   # 提交了，叫醒发件箱之前退出
    monkeypatch.setattr(h.notifier, "announce", announce_then_die)
    await h.runner.tick()
    assert len(announced) == 1
    restarted = ScheduleRunner(h.conn, settings, h.schedules, tasks, history, h.notifier,
                               h.runner.summaries, h.runner.notes, h.runner.lists, wake=h.wakeup.set, clock=h.clock)
    await restarted.tick()                                                      # 重启以后再扫一遍
    assert count("SELECT count(*) FROM outgoing WHERE schedule_id='sc_1'") == 1          # 同一个到点只有一条提醒
    assert count("SELECT count(*) FROM schedule_runs WHERE status='reminded'") == 1
    assert count("SELECT next_due_at FROM schedules WHERE id='sc_1'") > ts(2026, 11, 16, 12, 0)

async def test_user_paused_schedule_is_not_missed(sched_env):
    h = sched_env
    make(h.conn, due=ts(2026, 11, 16, 8, 0), status="paused")
    h.clock.t = ts(2026, 11, 20, 9, 0)
    await h.runner.tick()
    assert h.conn.execute("SELECT count(*) FROM schedule_runs").fetchone()[0] == 0

async def test_overlap_skipped_and_mentioned_in_next_delivery(sched_env):
    h = sched_env
    make(h.conn, due=ts(2026, 11, 16, 8, 0))
    h.clock.t = ts(2026, 11, 16, 8, 0, 5)
    [first] = await h.runner.tick()
    h.conn.execute("UPDATE schedules SET next_due_at=?", (ts(2026, 11, 16, 9, 0),))
    h.clock.t = ts(2026, 11, 16, 9, 0, 5)
    assert await h.runner.tick() == []
    assert h.conn.execute("SELECT status FROM schedule_runs ORDER BY due_at DESC").fetchone()[0] == "skipped_overlap"
    line = h.runner.skipped_line(first)
    assert "跳过了" in render_text(line) and h.runner.skipped_line(first) is None

async def test_reminder_makes_no_model_call(sched_env):
    h = sched_env
    make(h.conn, kind="reminder", due=ts(2026, 11, 15, 15, 0), text="交报告")
    h.clock.t = ts(2026, 11, 15, 15, 0, 3)
    assert await h.runner.tick() == []
    assert render_text([i for i in h.outgoing if i.get("body")][-1]["body"]) == "提醒：每周一早上 8 点，交报告"
    assert h.conn.execute("SELECT count(*) FROM model_calls").fetchone()[0] == 0
    assert h.conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0

async def test_edit_command_keeps_original_text_kind_and_drawer(sched_env):
    """真走"改第1个定时任务：改成每周二"：模型只给了新时间，其余照原来的。"""
    h = sched_env
    make(h.conn, kind="reminder", due=ts(2026, 11, 16, 8, 0), text="交周报")
    h.clock.t = ts(2026, 11, 14, 10, 0)
    await h.say("我的定时任务")
    h.bg.outputs = [{"understood": True, "rule": {"type": "weekly", "days": [1], "time": "08:00"}}]
    await h.say("改第1个定时任务：改成每周二")
    assert '"交周报"' in h.bg.calls[-1]["user"] and "改成每周二" in h.bg.calls[-1]["user"]
    await h.cards.answer(h.cards.open_cards()[0].id, "confirm", "client")
    row = h.conn.execute("SELECT id, drawer, task_text, kind, rule FROM schedules WHERE status='active'").fetchone()
    assert row[0] == "sc_1" and row[1:4] == ("work", "交周报", "reminder") and json.loads(row[4])["days"] == [1]
    assert h.conn.execute("SELECT status, replaces FROM schedules WHERE id!='sc_1'").fetchone() == ("merged", "sc_1")

async def test_edit_time_only_keeps_summary_notes_and_identity(sched_env):
    """周报从周一改到周二：下次到点还是同一个定时任务，摘要和笔记照样按它找得到。"""
    h = sched_env
    make(h.conn, due=ts(2026, 11, 16, 8, 0))
    h.clock.t = ts(2026, 11, 16, 8, 0, 5)
    [first] = await h.runner.tick()
    h.tasks.transition(first, S.RUNNING, "s"); h.tasks.transition(first, S.DONE, "x")
    h.clock.t = ts(2026, 11, 16, 12, 0)
    await h.say("我的定时任务")
    h.bg.outputs = [{"understood": True, "rule": {"type": "weekly", "days": [1], "time": "08:00"}}]
    await h.say("改第1个定时任务：改成每周二")
    await h.cards.answer(h.cards.open_cards()[0].id, "confirm", "client")
    assert h.conn.execute("SELECT next_due_at FROM schedules WHERE id='sc_1'").fetchone()[0] == ts(2026, 11, 17, 8, 0)
    seen = []
    h.runner.summaries.latest = lambda drawer, schedule_id=None, **kw: seen.append(("summary", schedule_id)) or None
    h.runner.notes.for_schedule = lambda sid, limit, max_chars: seen.append(("notes", sid)) or []
    h.clock.t = ts(2026, 11, 17, 8, 0, 5)
    [second] = await h.runner.tick()
    assert h.tasks.get(second).schedule_id == h.tasks.get(first).schedule_id == "sc_1"
    assert seen == [("summary", "sc_1"), ("notes", "sc_1")]
    assert [r[0] for r in h.conn.execute("SELECT DISTINCT schedule_id FROM schedule_runs")] == ["sc_1"]

async def test_followup_changes_reach_next_run(sched_env):
    """A 到点交付 → 你要求改，开了接着做的 B → B 写了笔记和摘要 → 下次到点读到的是 B 的结果。"""
    from megent.tasks.store import Origin, schedule_of
    h = sched_env
    make(h.conn, due=ts(2026, 11, 16, 8, 0))
    h.clock.t = ts(2026, 11, 16, 8, 0, 5)
    [a] = await h.runner.tick()
    h.tasks.transition(a, S.RUNNING, "s"); h.tasks.transition(a, S.DONE, "x")
    b = h.tasks.create(h.history.new_session("pending"), "周报·接着", "client", drawer=h.tasks.get(a).drawer,
                       prompt_version="stage2-1", origin=Origin.FOLLOWUP, follows_task=a)
    e = h.history.append(b.session_id, K.USER_MESSAGE, {"text": "以后只列要我处理的"}, role="user", channel="client")
    assert h.tasks.get(b.id).schedule_id is None and schedule_of(h.conn, b.id) == "sc_1"
    r = h.calls.record(b.id, 1, "c1", "Bash", {"command": "x"}, "ok")
    h.runner.notes.write(b.id, "work", "周报", "只列需要 Alex 处理的邮件", [r])
    h.tasks.transition(b.id, S.RUNNING, "s"); h.tasks.transition(b.id, S.DONE, "x")
    h.bg.outputs = [{"done": "第一版周报", "stopped_at": "已交付", "open_points": "无", "source_entry_ids": []},
                    {"done": "改成只列要 Alex 处理的", "stopped_at": "已交付", "open_points": "无", "source_entry_ids": [e]}]
    assert await h.runner.summaries.run_once() == 1 and await h.runner.summaries.run_once() == 1
    h.clock.t = ts(2026, 11, 23, 8, 0, 5)
    [c] = await h.runner.tick()
    note = h.history.path_to_root(h.tasks.get(c).session_id)[1].content["text"]
    assert "改成只列要 Alex 处理的" in note and "第一版周报" not in note
    assert "只列需要 Alex 处理的邮件" in note

async def test_edit_not_understood_leaves_schedule_alone(sched_env):
    h = sched_env
    make(h.conn, due=ts(2026, 11, 16, 8, 0))
    await h.say("我的定时任务")
    h.bg.outputs = [{"understood": False}]
    await h.say("改第1个定时任务：随便吧")
    assert "没看懂" in render_text([i for i in h.outgoing if i.get("body")][-1]["body"])
    assert h.conn.execute("SELECT count(*) FROM schedules").fetchone()[0] == 1

async def test_catch_up_reminder_only_sends_words(sched_env):
    """错过的提醒补一次：只把原话发出去，不变成让 agent 去做这件事。"""
    h = sched_env
    make(h.conn, kind="reminder", due=ts(2026, 11, 9, 8, 0), text="整理账单")
    h.clock.t = ts(2026, 11, 10, 9, 0)
    await h.runner.tick()
    assert h.conn.execute("SELECT status FROM schedule_runs").fetchone()[0] == "missed"
    await h.say("我的定时任务")
    await h.say("补第1个定时任务")
    assert render_text([i for i in h.outgoing if i.get("body")][-1]["body"]) == "提醒：每周一早上 8 点，整理账单"
    assert h.conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
    assert h.conn.execute("SELECT count(*) FROM model_calls").fetchone()[0] == 0

async def test_catch_up_straight_from_missed_notice(sched_env):
    """没看"我的定时任务"、或者看的是旧清单，照着错过通知说"补第 1 个"：补的就是通知里的第 1 个，
    包括已经结束的一次性任务。"""
    h = sched_env
    make(h.conn, "sc_1", due=ts(2026, 11, 16, 8, 0))                         # 没错过
    make(h.conn, "sc_2", due=ts(2026, 11, 9, 8, 0), text="交季度报表", rule='{"type":"once","at":"2026-11-09T08:00"}')
    h.clock.t = ts(2026, 11, 8, 9, 0)
    await h.say("我的定时任务")                                                 # 旧清单：1 是 sc_1，2 是 sc_2
    h.clock.t = ts(2026, 11, 10, 9, 0)
    await h.runner.tick()
    assert h.conn.execute("SELECT status FROM schedules WHERE id='sc_2'").fetchone()[0] == "finished"
    assert await h.runner.tell_missed() == 1
    notice = render_text([i for i in h.outgoing if i.get("body")][-1]["body"])
    assert "第 1 个" in notice and "交季度报表" in notice and "第 2 个" not in notice
    await h.say("补第1个定时任务")
    [sid] = [r[0] for r in h.conn.execute("SELECT schedule_id FROM tasks")]
    assert sid == "sc_2"

async def test_catch_up_task_starts_a_task(sched_env):
    h = sched_env
    make(h.conn, due=ts(2026, 11, 9, 8, 0))
    h.clock.t = ts(2026, 11, 10, 9, 0)
    await h.runner.tick()
    await h.say("我的定时任务")
    await h.say("补第1个定时任务")
    t = h.tasks.get(h.conn.execute("SELECT id FROM tasks").fetchone()[0])
    assert t.schedule_id == "sc_1" and t.origin is Origin.SCHEDULED

async def test_resume_once_after_its_time_passed_expires(sched_env):
    """15:00 的提醒 14:50 暂停，16:00 才恢复：不能显示"恢复了"却永远不到点，也不自动补发。"""
    h = sched_env
    make(h.conn, kind="reminder", due=ts(2026, 11, 15, 15, 0), status="paused", text="交报告",
         rule='{"type":"once","at":"2026-11-15T15:00"}')
    h.clock.t = ts(2026, 11, 15, 16, 0)
    await h.say("我的定时任务")
    await h.say("恢复第1个定时任务")
    assert h.conn.execute("SELECT status, next_due_at FROM schedules").fetchone() == ("expired", None)
    reply = render_text([i for i in h.outgoing if i.get("body")][-1]["body"])
    assert "暂停期间已经过了" in reply and "恢复了" not in reply
    n_out = len(h.outgoing)
    assert await h.runner.tick() == []
    assert h.conn.execute("SELECT count(*) FROM schedule_runs").fetchone()[0] == 0
    assert not any("提醒：" in render_text(i["body"]) for i in h.outgoing[n_out:] if i.get("body"))

async def test_list_pause_delete_commands(sched_env):
    h = sched_env
    make(h.conn, due=ts(2026, 11, 16, 8, 0))
    await h.say("我的定时任务")
    assert "每周一 08:00：把上周审计相关的邮件总结发我" in render_text([i for i in h.outgoing if i.get("body")][-1]["body"])
    await h.say("暂停第1个定时任务")
    assert h.conn.execute("SELECT status FROM schedules").fetchone()[0] == "paused"
    await h.say("删掉第1个定时任务")
    assert h.conn.execute("SELECT status FROM schedules").fetchone()[0] == "deleted"


async def test_due_reminder_passes_schedule_id_for_quiet_hours(sched_env):
    h = sched_env
    seen = []
    h.notifier.hold_for = lambda tid, purpose, now, schedule_id=None: seen.append((tid, purpose, schedule_id))
    make(h.conn, kind="reminder", due=ts(2026, 11, 16, 23, 30), text="吃药")
    h.clock.t = ts(2026, 11, 16, 23, 30, 5)
    assert await h.runner.tick() == []
    assert (None, "notice", "sc_1") in seen
    assert h.conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


async def test_forgotten_schedule_note_is_removed_from_next_run_context(sched_env):
    h = sched_env
    make(h.conn, due=ts(2026, 11, 16, 8, 0))
    h.clock.t = ts(2026, 11, 16, 8, 0)
    [first] = await h.runner.tick()
    h.tasks.transition(first, S.RUNNING, "started")
    call = h.calls.record(first, 1, "c1", "Bash", {"command": "x"}, "ok")
    note = h.runner.notes.write(first, "work", "周报", "只列待处理的邮件", [call])
    h.tasks.transition(first, S.DONE, "delivered")
    h.clock.t = ts(2026, 11, 23, 8, 0)
    [second] = await h.runner.tick()
    session = h.tasks.get(second).session_id
    assert "只列待处理的邮件" in h.history.path_to_root(session)[1].content["text"]
    h.runner.notes.delete(note.id)
    assert "只列待处理的邮件" not in h.history.path_to_root(session)[1].content["text"]
    assert not h.conn.execute(
        "SELECT 1 FROM context_ledger WHERE task_id=? AND object_id=?", (second, note.id)).fetchone()


async def test_forgetting_confirmed_edit_clears_pending_copies_and_future_runs(sched_env):
    from megent.schedules.store import drop_for_entries

    h = sched_env
    make(h.conn, due=ts(2026, 11, 16, 8, 0))
    h.clock.t = ts(2026, 11, 16, 8, 0)
    [original_run] = await h.runner.tick()
    h.tasks.transition(original_run, S.RUNNING, "started")
    h.tasks.transition(original_run, S.DONE, "delivered")
    await h.say("我的定时任务")
    h.bg.outputs = [{"understood": True, "rule": {"type": "weekly", "days": [1], "time": "08:00"}}]
    await h.say("改第1个定时任务：改成每周二")
    await h.cards.answer(h.cards.open_cards()[0].id, "confirm", "client")
    edit_source = h.conn.execute("SELECT created_entry_id FROM schedules WHERE status='merged'").fetchone()[0]

    h.clock.t = ts(2026, 11, 17, 8, 0)
    [edited_run] = await h.runner.tick()
    assert "改成每周二" in h.history.path_to_root(h.tasks.get(edited_run).session_id)[1].content["text"]
    h.history.delete(edit_source)
    copied = drop_for_entries(h.conn, [edit_source])
    assert len(copied) == 2
    assert drop_for_entries(h.conn, [edit_source]) == []

    assert h.schedules.get("sc_1")["status"] == "deleted"
    assert h.schedules.get("sc_1")["text"] == ""
    assert h.tasks.get(edited_run).state is S.CANCELLED
    assert all(e.deleted for e in h.history.path_to_root(h.tasks.get(edited_run).session_id))
    assert not h.history.path_to_root(h.tasks.get(original_run).session_id)[0].deleted
    h.clock.t = ts(2026, 11, 24, 8, 0)
    assert await h.runner.tick() == []
