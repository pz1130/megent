# tests/control/test_client_api_v3.py
import json
from datetime import datetime, timedelta, timezone

import pytest

from megent.cards import CardOption
from megent.control.client_api import API_VERSION, CLIENT_METHODS
from megent.db import transaction
from megent.harness.limits import CONV_ENDED_DAYS
from megent.rpc.protocol import RpcError
from megent.tasks.store import Origin, TaskState as S


def test_version_and_methods():
    assert API_VERSION == 14
    assert {
        "task.get", "task.pause", "task.resume", "task.stop", "task.undo", "pause.all", "continue.all",
        "notes.list", "notes.void", "notes.delete", "schedules.list", "schedules.pause", "schedules.resume",
        "schedules.delete", "conv.list",
    } <= CLIENT_METHODS


async def test_home_counts_match_list(api3):
    h = api3
    a = await h.submit("审计邮件")
    h.tasks.pause(a.id, "user", "user")
    b = await h.submit("周报")
    h.tasks.transition(b.id, S.RUNNING, "s")
    await h.cards.create(None, "test", {"text": "测试卡"}, [CardOption(id="a", label="A")])
    home = await h.call("home.get")
    assert home["api_version"] == 14 and home["needs_you_count"] == len(home["needs_you"]) == 2
    assert {x.get("waiting") for x in home["needs_you"]} == {"暂停中，等你发\"继续\"：审计邮件", "等你点：测试卡"}
    assert [t["title"] for t in home["tasks"] if t["waiting"] is None] == ["周报"]
    assert home["budget"]["limit"] is None
    assert not any(p.get("text_key") == "health.budget_unset" for p in home["health"]["problems"])


async def test_task_waiting_on_its_own_card_is_counted_once(api3):
    h = api3
    a = await h.submit("回审计邮件")
    await h.cards.create(a.id, "task_question", {"text": "用哪个模板？"}, [CardOption(id="a", label="A")])
    home = await h.call("home.get")
    assert home["needs_you_count"] == len(home["needs_you"]) == 1
    assert home["needs_you"][0]["kind"] != "task"  # 留的是那张卡
    assert home["needs_you"][0]["waiting"] == "等你回答：用哪个模板？"


async def test_task_detail(api3, home, tasks):
    h = api3
    t = await h.submit("把表格转成 PDF")
    h.plans.save(t.id, [{"text": "转换", "done": True}])
    h.calls.record(t.id, 1, "c1", "Bash", {"command": "x"}, "ok", exit_code=0)
    run_id = tasks.start_run(t.id, 1, "work")
    h.conn.execute("UPDATE task_runs SET started_at=10, ended_at=22.5 WHERE id=?", (run_id,))
    d = await h.call("task.get", {"task_id": t.id})
    assert d["words"] == ["把表格转成 PDF"] and d["plan"]["steps"][0]["done"] is True
    assert d["steps"][0]["tool"] == "Bash" and d["delivery"] is None and d["can_undo"] is False
    assert d["run_seconds"] == 12.5
    assert d["mode"] == "normal"
    assert d["thinking"] == "on" and d["effort"] == "medium" and d["memory_search"] == "auto"


async def test_task_detail_steps_delivery_and_installs(api3, home):
    h = api3
    t = await h.submit("把表格转成 PDF")
    h.plans.save(t.id, [{"text": "转换", "done": True}])
    h.calls.record(t.id, 1, "c1", "Bash", {"command": "x"}, "ok", exit_code=0)
    h.calls.reserve(t.id, 1, "c2", "Bash", {"command": "running"})  # running step must be excluded
    h.conn.execute(
        "INSERT INTO task_installs(task_id,source,spec,reason,plan_step,cache_key,ok,created_at) "
        "VALUES (?,'pypi','tabulate','转表格',1,'pypi:tabulate',1,'2026-11-14T08:00:00.000Z'),"
        "       (?,'pypi','broken','失败的',1,'pypi:broken',0,'2026-11-14T08:01:00.000Z')",
        (t.id, t.id),
    )
    h.conn.execute(
        "INSERT INTO deliveries(task_id,verified,unverified,not_done,files,nothing_to_do,outgoing_id,created_at) "
        "VALUES (?,?,?,?,?,NULL,NULL,'2026-11-14T08:02:00.000Z')",
        (
            t.id,
            json.dumps([]),
            json.dumps([{"text": "初稿", "why": None}], ensure_ascii=False),
            json.dumps([]),
            json.dumps([{"path": "out/a.pdf", "name": "a.pdf", "fingerprint": "abc", "stored": "/tmp/a.pdf"}]),
        ),
    )
    d = await h.call("task.get", {"task_id": t.id})
    assert d["words"] == ["把表格转成 PDF"] and d["plan"]["steps"][0]["done"] is True
    assert len(d["steps"]) == 1 and d["steps"][0]["tool"] == "Bash" and d["steps"][0]["outcome"] == "ok"
    assert d["delivery"]["files"] == ["a.pdf"]
    assert d["delivery"]["unverified"] == [{"text": "初稿", "why": None}]
    assert d["installs"] == [{"source": "pypi", "spec": "tabulate", "reason": "转表格"}]
    assert d["can_undo"] is False


async def test_pause_resume_and_continue_all(api3):
    h = api3
    t = await h.submit("x")
    assert (await h.call("task.pause", {"task_id": t.id}))["ok"]
    assert h.tasks.get(t.id).state is S.PAUSED
    assert (await h.call("task.resume", {"task_id": t.id}))["ok"]
    assert (await h.call("pause.all"))["ok"] and h.settings.get("system.paused_all")
    assert (await h.call("continue.all"))["reason_key"] == "task.continued.all"


async def test_undo_checks_and_stop(api3, home):
    h = api3
    t = await h.submit("x")

    # Undo checks: running -> undo.running; open run / restoring -> undo.finishing; paused with changes -> ok + redo
    work = home.task_dirs(t.id).work
    work.mkdir(parents=True, exist_ok=True)
    (work / "a.txt").write_text("before", encoding="utf-8")
    h.snapshots.take(t.id, "start")
    (work / "a.txt").write_text("after", encoding="utf-8")

    h.tasks.transition(t.id, S.RUNNING, "s")
    assert await h.call("task.undo", {"task_id": t.id, "redo": False}) == {"ok": False, "reason_key": "undo.running"}

    run_id = h.tasks.start_run(t.id, 1, "work")
    h.tasks.pause(t.id, "user", "user")
    assert await h.call("task.undo", {"task_id": t.id, "redo": False}) == {"ok": False, "reason_key": "undo.finishing"}

    h.tasks.end_run(run_id, "parked")
    h.snapshots.restoring.add(t.id)
    try:
        assert await h.call("task.undo", {"task_id": t.id, "redo": False}) == {
            "ok": False,
            "reason_key": "undo.finishing",
        }
    finally:
        h.snapshots.restoring.discard(t.id)

    assert (await h.call("task.get", {"task_id": t.id}))["can_undo"] is True
    assert await h.call("task.undo", {"task_id": t.id, "redo": False}) == {"ok": True, "reason_key": None}
    assert (work / "a.txt").read_text(encoding="utf-8") == "before"
    assert await h.call("task.undo", {"task_id": t.id, "redo": True}) == {"ok": True, "reason_key": None}
    assert (work / "a.txt").read_text(encoding="utf-8") == "after"

    # task.stop stops the single task
    assert (await h.call("task.stop", {"task_id": t.id}))["ok"] is True
    assert h.tasks.get(t.id).state is S.CANCELLED


async def test_notes_and_schedules_endpoints(api3):
    h = api3
    t = await h.submit("整理发票")
    cid = h.calls.record(t.id, 1, "c1", "Bash", {"command": "ls"}, "ok", exit_code=0)
    n1 = h.notes.write(t.id, str(t.drawer), "报销", "发票在订单页", [cid])

    listed = (await h.call("notes.list", {"drawer": str(t.drawer)}))["notes"]
    assert [n["id"] for n in listed] == [n1.id]
    assert listed[0]["basis"] == [cid] and listed[0]["status"] == "active"
    assert (await h.call("notes.list", {"drawer": "work"}))["notes"] == []

    assert (await h.call("notes.void", {"note_id": n1.id}))["ok"] is True
    assert h.notes.get(n1.id).status == "void"
    assert (await h.call("notes.delete", {"note_id": n1.id}))["ok"] is True
    assert h.notes.get(n1.id).status == "deleted"
    assert (await h.call("notes.delete", {"note_id": n1.id}))["ok"] is False

    # Schedules list / pause / resume / delete
    h.conn.execute(
        "INSERT INTO schedules (id, drawer, text, task_text, kind, rule, est_run, est_month, est_currency, "
        "est_estimated, status, next_due_at, created_entry_id, created_at, updated_at) "
        "VALUES ('sc_1', 'work', '每周一早上 8 点发周报', '发周报', 'task', ?, 1.0, 4.0, 'CNY', 1, 'active', "
        "1763251200, 1, '2026-11-14T08:00:00.000Z', '2026-11-14T08:00:00.000Z')",
        (json.dumps({"type": "weekly", "days": [0], "time": "08:00"}),),
    )
    scheds = (await h.call("schedules.list"))["schedules"]
    assert len(scheds) == 1
    assert scheds[0]["id"] == "sc_1" and scheds[0]["when"] == "每周一 08:00"
    assert scheds[0]["est"] == "1.00 CNY（估算）" and scheds[0]["status"] == "active"

    assert (await h.call("schedules.pause", {"schedule_id": "sc_1"}))["ok"] is True
    assert h.schedules.get("sc_1")["status"] == "paused"
    assert (await h.call("schedules.resume", {"schedule_id": "sc_1"}))["ok"] is True
    assert h.schedules.get("sc_1")["status"] == "active"
    assert (await h.call("schedules.delete", {"schedule_id": "sc_1"}))["ok"] is True
    assert h.schedules.get("sc_1")["status"] == "deleted"
    assert (await h.call("schedules.list"))["schedules"] == []
    assert (await h.call("schedules.delete", {"schedule_id": "sc_1"}))["ok"] is False
    for status in ("deleted", "finished", "pending"):
        h.conn.execute("UPDATE schedules SET status=? WHERE id='sc_1'", (status,))
        detail = (await h.call("schedules.list", {"schedule_id": "sc_1"}))["schedules"]
        if status == "pending":
            assert detail == []
        else:
            assert detail[0]["when"] == "每周一 08:00" and detail[0]["status"] == status


async def test_settings_get_includes_stage2_state_fields(api3):
    h = api3
    h.settings.set("models.pending_work", {"provider": "anthropic", "model": "m2"})
    h.settings.set("models.pending_background", {"provider": "anthropic", "model": "bg2"})
    await h.call("pause.all")
    snap = await h.call("settings.get")
    assert snap["models.pending_work"] == {"provider": "anthropic", "model": "m2"}
    assert snap["models.pending_background"] == {"provider": "anthropic", "model": "bg2"}
    assert snap["system.paused_all"]["by"] == "user"


def own(h, *tasks):
    """Mark tasks as opened with "+ new conversation" (route 'button'), so each gets its own conversation.
    Tasks opened in the main chat or Feishu stay in the main chat."""
    for task in tasks:
        h.conn.execute("INSERT INTO route_log(channel, external_id, route, task_id, candidates, at) "
                       "VALUES ('client', ?, 'button', ?, '[]', 'x')", (f"own-{task.id}", task.id))


async def test_conversations_group_followups_and_schedule_runs(api3):
    from megent.control.conversations import conversation_of

    h = api3
    a = await h.submit("写报告")
    f = h.tasks.create(h.history.new_session("pending"), "写报告·接着", "client", origin=Origin.FOLLOWUP, follows_task=a.id)
    f2 = h.tasks.create(h.history.new_session("pending"), "写报告·再接着", "client", origin=Origin.FOLLOWUP, follows_task=f.id)
    b = await h.submit("周报")
    own(h, a, b)
    h.conn.execute(
        "INSERT INTO schedules (id, drawer, text, task_text, kind, rule, status, created_entry_id, created_at, updated_at) "
        "VALUES ('sc_1', 'work', '每周一 8 点发周报', '发周报给王总', 'task', '{}', 'active', 1, 'x', 'x')"
    )
    run = h.tasks.create(h.history.new_session("pending"), "发周报给王总", "schedule", origin=Origin.SCHEDULED, schedule_id="sc_1")
    assert conversation_of(h.conn, f2.id) == conversation_of(h.conn, a.id) == f"t:{a.id}"
    assert conversation_of(h.conn, run.id) == "s:sc_1" and conversation_of(h.conn, None) == "general"
    convs = (await h.call("conv.list"))["conversations"]
    ids = [c["id"] for c in convs]
    assert ids.count(f"t:{a.id}") == 1 and f"t:{f.id}" not in ids and f"t:{b.id}" in ids and "s:sc_1" in ids
    assert ids[-1] == "general"
    row = next(c for c in convs if c["id"] == f"t:{a.id}")
    assert row["title"] == "写报告" and row["task_ids"] == [a.id, f.id, f2.id] and row["latest_task"] == f2.id
    assert row["latest_run"] is None
    sched = next(c for c in convs if c["id"] == "s:sc_1")
    assert sched["title"] == "发周报给王总" and sched["latest_task"] == run.id == sched["latest_run"]


async def test_conv_list_ordering_and_30_day_ended_cutoff(api3):
    h = api3
    old_done = await h.submit("很久以前")
    h.tasks.transition(old_done.id, S.RUNNING, "s")
    h.tasks.transition(old_done.id, S.DONE, "ok")
    old_ts = (datetime.now(timezone.utc) - timedelta(days=CONV_ENDED_DAYS + 5)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    h.conn.execute("UPDATE tasks SET created_at=?, updated_at=? WHERE id=?", (old_ts, old_ts, old_done.id))
    h.conn.execute("UPDATE entries SET created_at=? WHERE session_id=?", (old_ts, old_done.session_id))

    recent_done = await h.submit("昨天做完")
    h.tasks.transition(recent_done.id, S.RUNNING, "s")
    h.tasks.transition(recent_done.id, S.DONE, "ok")

    active = await h.submit("正在做")
    h.tasks.transition(active.id, S.RUNNING, "s")

    waiting = await h.submit("等我处理")
    h.tasks.pause(waiting.id, "user", "user")
    own(h, old_done, recent_done, active, waiting)

    await h.cards.create(None, "test", {"text": "综合里的卡"}, [CardOption(id="a", label="A")])

    convs = (await h.call("conv.list"))["conversations"]
    ids = [c["id"] for c in convs]
    assert f"t:{old_done.id}" not in ids
    assert ids == [f"t:{waiting.id}", f"t:{active.id}", f"t:{recent_done.id}", "general"]
    assert convs[-1]["waiting"] == "等你点：综合里的卡"


async def test_schedule_conversation_follows_the_followup_task(api3):
    """定时任务的 A 交付后你要求修改、开了 B：对话的输入和按钮指向 B，再说一句进 B 的收件箱，不另开 C。"""
    h = api3
    h.conn.execute(
        "INSERT INTO schedules (id, drawer, text, task_text, kind, rule, status, created_entry_id, created_at, updated_at) "
        "VALUES ('sc_1', 'work', '每周一 8 点发周报', '发周报给王总', 'task', '{}', 'active', 1, 'x', 'x')"
    )
    a = h.tasks.create(h.history.new_session("pending"), "发周报给王总", "schedule", origin=Origin.SCHEDULED, schedule_id="sc_1")
    h.tasks.transition(a.id, S.RUNNING, "s")
    h.tasks.transition(a.id, S.DONE, "x")
    b = h.tasks.create(h.history.new_session("pending"), "发周报给王总·接着", "client", origin=Origin.FOLLOWUP, follows_task=a.id)
    h.tasks.transition(b.id, S.RUNNING, "s")
    sched = next(c for c in (await h.call("conv.list"))["conversations"] if c["id"] == "s:sc_1")
    assert sched["task_ids"] == [a.id, b.id] and sched["latest_task"] == b.id and sched["latest_run"] == a.id
    n_tasks = h.conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
    await h.call("chat.send", {"client_msg_id": "m1", "text": "再加一句谢谢", "task_id": sched["latest_task"]})
    assert h.conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == n_tasks
    assert [r[0] for r in h.conn.execute("SELECT text FROM task_inbox WHERE task_id=?", (b.id,))] == ["再加一句谢谢"]


async def test_reminder_lands_in_its_schedule_conversation(api3):
    """纯提醒没有任务编号：推送和之后（包括重启后）的 chat.list 都归到那个定时任务的对话，不进综合。"""
    h = api3
    h.conn.execute(
        "INSERT INTO schedules (id, drawer, text, task_text, kind, rule, status, created_entry_id, created_at, updated_at) "
        "VALUES ('sc_1', 'work', '每天 9 点提醒我吃药', '吃药', 'reminder', '{}', 'active', 1, 'x', 'x')"
    )
    with transaction(h.conn):
        oid = h.notifier.enqueue(None, "text", {"text": "提醒：吃药"}, channels=[], purpose="notice", schedule_id="sc_1")
    # enqueue 只写库；提交后由调用方 announce（定时任务的 runner 就是这样做的），没有后台自动推送
    await h.notifier.announce(oid)
    text = lambda i: (i.get("body") or {}).get("text")
    pushed = [i for i in h.outgoing if text(i) == "提醒：吃药"][-1]
    assert pushed["conversation"] == "s:sc_1"
    mine = await h.call("chat.list", {"conversation": "s:sc_1"})  # 库里查的：重启后一样
    assert [text(i) for i in mine if text(i)] == ["提醒：吃药"]
    general = await h.call("chat.list", {"conversation": "general"})
    assert not [i for i in general if text(i) == "提醒：吃药"]


async def test_chat_list_by_conversation(api3):
    h = api3
    a = await h.submit("写报告")
    b = await h.submit("订餐厅")
    own(h, a, b)
    with transaction(h.conn):
        h.notifier.enqueue(a.id, "text", {"text": "报告初稿好了"}, channels=[], purpose="progress")
    await h.cards.create(None, "test", {"text": "测试卡"}, [CardOption(id="a", label="A")])
    mine = await h.call("chat.list", {"conversation": f"t:{a.id}"})
    assert {i["conversation"] for i in mine} == {f"t:{a.id}"} and {i["task_id"] for i in mine} == {a.id}
    general = await h.call("chat.list", {"conversation": "general"})
    assert general and all(i["task_id"] is None for i in general if i["kind"] != "routed")
    everything = await h.call("chat.list", {})
    assert {i["task_id"] for i in everything} >= {a.id, b.id, None}  # 不给对话就是第 2 版的全部


async def test_new_conversation_and_routed_line_in_general(api3):
    h = api3
    a = await h.submit("写审计邮件")
    own(h, a)
    h.tasks.transition(a.id, S.RUNNING, "s")
    r = await h.call("chat.send", {"client_msg_id": "m1", "text": "帮我订周五的餐厅", "new_conversation": True})
    assert r["task_id"] != a.id and r["conversation"] == f"t:{r['task_id']}"
    repeated = await h.call("chat.send", {"client_msg_id": "m1", "text": "帮我订周五的餐厅", "new_conversation": True})
    assert repeated == {**r, "duplicate": True}
    h.bg.outputs = [{"target": a.id, "clear": True}]
    r2 = await h.call("chat.send", {"client_msg_id": "m2", "text": "改短一点"})  # 在综合里说
    assert r2["conversation"] is None  # 进了 a 的收件箱，没开新事
    general = await h.call("chat.list", {"conversation": "general"})
    routed = [i for i in general if i["kind"] == "routed"]
    assert [(i["task_id"], i["new"]) for i in routed] == [(a.id, False)]  # 按钮开的新事不在综合里留一行
    # Pushed routed item is also present in outgoing
    assert any(i.get("kind") == "routed" and i.get("task_id") == a.id and i.get("conversation") == "general" for i in h.outgoing)


async def test_paging_before_inbox_and_routed_items(api3):
    """翻页正好以没读的插话或综合里的归属行为界：不能报 bad before_id。"""
    h = api3
    a = await h.submit("写审计邮件")
    own(h, a)
    h.tasks.transition(a.id, S.RUNNING, "s")
    h.bg.outputs = [{"target": a.id, "clear": True}]
    await h.call("chat.send", {"client_msg_id": "m1", "text": "改短一点"})  # 进了 a 的收件箱，还没读
    mine = await h.call("chat.list", {"conversation": f"t:{a.id}"})
    inbox_item = [i for i in mine if str(i["id"]).startswith("inbox:")][0]
    older = await h.call("chat.list", {"conversation": f"t:{a.id}", "before_id": inbox_item["id"]})
    assert inbox_item["id"] not in [i["id"] for i in older]
    general = await h.call("chat.list", {"conversation": "general"})
    routed = [i for i in general if i["kind"] == "routed"][0]
    older = await h.call("chat.list", {"conversation": "general", "before_id": routed["id"]})
    assert routed["id"] not in [i["id"] for i in older]


async def test_routed_line_pushed_after_asking_which_task(api3):
    """综合里说的话先出"是哪件事"的卡、点了才归过去：那时也要推一条归属行。"""
    h = api3
    a = await h.submit("写审计邮件")
    h.tasks.transition(a.id, S.RUNNING, "s")
    b = await h.submit("订餐厅")
    own(h, a, b)
    h.tasks.transition(b.id, S.RUNNING, "s")
    h.bg.outputs = [{"target": "new", "clear": False}]
    await h.call("chat.send", {"client_msg_id": "m1", "text": "改短一点"})
    card = [c for c in h.cards.open_cards() if c.kind == "route_which"][0]
    await h.cards.answer(card.id, [o for o in card.options if o.label == "写审计邮件"][0].id, "client")
    assert any(i.get("kind") == "routed" and i.get("task_id") == a.id for i in h.outgoing)
    general = await h.call("chat.list", {"conversation": "general"})
    assert [(i["task_id"], i["new"]) for i in general if i["kind"] == "routed"] == [(a.id, False)]


async def test_quarantine_refuses_new_methods(api3):
    h = api3
    h.settings.set("system.quarantine", True)
    for method, params in (
        ("notes.list", {"drawer": None}),
        ("conv.list", {}),
        ("task.get", {"task_id": "t_1"}),
        ("task.pause", {"task_id": "t_1"}),
        ("task.resume", {"task_id": "t_1"}),
        ("task.stop", {"task_id": "t_1"}),
        ("task.undo", {"task_id": "t_1", "redo": False}),
        ("pause.all", {}),
        ("continue.all", {}),
        ("schedules.list", {}),
    ):
        with pytest.raises(RpcError):
            await h.call(method, params)
    home = await h.call("home.get")
    assert home["api_version"] == 14 and home["needs_you_count"] == 0 and home["needs_you"] == []


async def test_conversation_is_decided_by_the_earliest_task_only(api3):
    """只看最早那件有没有 schedule_id：链条中间某件带了 schedule_id 也不改归属。"""
    from megent.control.conversations import conversation_of

    h = api3
    h.conn.execute(
        "INSERT INTO schedules (id, drawer, text, task_text, kind, rule, status, created_entry_id, created_at, updated_at) "
        "VALUES ('sc_1', 'work', '每周一 8 点发周报', '发周报给王总', 'task', '{}', 'active', 1, 'x', 'x')"
    )
    root = await h.submit("写报告")
    own(h, root)
    mid = h.tasks.create(h.history.new_session("pending"), "写报告·接着", "client", origin=Origin.FOLLOWUP,
                         follows_task=root.id)
    h.conn.execute("UPDATE tasks SET schedule_id='sc_1' WHERE id=?", (mid.id,))
    leaf = h.tasks.create(h.history.new_session("pending"), "写报告·再接着", "client", origin=Origin.FOLLOWUP,
                          follows_task=mid.id)
    assert conversation_of(h.conn, leaf.id) == conversation_of(h.conn, mid.id) == f"t:{root.id}"


async def test_conversation_of_follow_up_cycle_terminates(api3):
    from megent.control.conversations import conversation_of

    h = api3
    a = await h.submit("甲")
    own(h, a)
    b = h.tasks.create(h.history.new_session("pending"), "乙", "client", origin=Origin.FOLLOWUP, follows_task=a.id)
    h.conn.execute("UPDATE tasks SET follows_task=? WHERE id=?", (b.id, a.id))     # 坏数据：成环
    assert conversation_of(h.conn, b.id) in (f"t:{a.id}", f"t:{b.id}")


async def test_copy_me_lines_stay_in_general(api3):
    """复制我的消息 task_id 是 cm_…，归到 copyme:pe_me 独立对话，不在综合里、也不归到不存在的任务对话。"""
    h = api3
    with transaction(h.conn):
        h.conn.execute("INSERT INTO copyme_sessions (owner, persona_id, started_at) VALUES ('cm_abc', 'pe_me', 't')")
        oid = h.notifier.enqueue("cm_abc", "text", {"text": "开始模仿"}, channels=[])
    await h.notifier.announce(oid)
    text = lambda i: (i.get("body") or {}).get("text")
    pushed = [i for i in h.outgoing if text(i) == "开始模仿"][-1]
    assert pushed["conversation"] == "copyme:pe_me"
    general = await h.call("chat.list", {"conversation": "general"})
    assert [i for i in general if text(i) == "开始模仿"] == []
    cm = await h.call("chat.list", {"conversation": "copyme:pe_me"})
    assert [i["conversation"] for i in cm if text(i) == "开始模仿"] == ["copyme:pe_me"]
    assert all(c["id"] != "t:cm_abc" for c in (await h.call("conv.list"))["conversations"])


async def test_routed_line_marks_new_task_opened_from_which_card(api3):
    """综合里说的话先问"是哪件事"、你点了"新的一件事"：归属行是"开了新的一件事"。"""
    h = api3
    a = await h.submit("写审计邮件")
    h.tasks.transition(a.id, S.RUNNING, "s")
    b = await h.submit("订餐厅")
    h.tasks.transition(b.id, S.RUNNING, "s")
    h.bg.outputs = [{"target": "new", "clear": False}]
    await h.call("chat.send", {"client_msg_id": "m1", "text": "帮我查一下天气"})
    card = [c for c in h.cards.open_cards() if c.kind == "route_which"][0]
    await h.cards.answer(card.id, "new", "client")
    # The new task was opened from the main chat, so it stays there: no "opened a new task" line.
    general = await h.call("chat.list", {"conversation": "general"})
    assert not [i for i in general if i["kind"] == "routed"]
    new_tid = h.conn.execute("SELECT task_id FROM route_log WHERE task_id NOT IN (?, ?) AND task_id IS NOT NULL",
                             (a.id, b.id)).fetchone()[0]
    convs = (await h.call("conv.list"))["conversations"]
    assert new_tid in convs[-1]["task_ids"] and convs[-1]["id"] == "general"


async def test_chat_list_rejects_unknown_conversation_shape(api3):
    h = api3
    for bad in ("x:1", "t:", "s:", 5):
        with pytest.raises(RpcError):
            await h.call("chat.list", {"conversation": bad})


async def test_unconfirmed_schedule_proposal_is_not_a_conversation(api3):
    """定时任务点了确认才生效：还在等确认的提议不成对话；确认以后才出现。"""
    h = api3
    sid = await h.schedules.propose("每天 8 点发周报给王总", 1, {"kind": "task", "rule": {"type": "daily", "time": "08:00"},
                                                           "task_text": "发周报给王总"}, drawer="work")
    assert h.schedules.get(sid)["status"] == "pending"
    assert f"s:{sid}" not in [c["id"] for c in (await h.call("conv.list"))["conversations"]]
    card = [c for c in h.cards.open_cards() if c.data.get("schedule_id") == sid][0]
    await h.cards.answer(card.id, "confirm", "client")
    assert h.schedules.get(sid)["status"] == "active"
    row = next(c for c in (await h.call("conv.list"))["conversations"] if c["id"] == f"s:{sid}")
    assert row["ended"] is False and row["latest_task"] is None and row["latest_run"] is None


async def test_schedule_said_in_new_conversation_gets_a_card(api3):
    """现场验收 2026-11-21：新对话里说"3 分钟后提醒我：喝水"要出确认卡，不能开成一件事；认不出的照旧开新事。"""
    h = api3
    h.commands.schedules, h.commands.bg = h.schedules, h.bg       # 这个夹具默认没接定时任务的识别
    h.bg.outputs = [{"is_schedule": True, "kind": "reminder", "rule": {"type": "once", "at": "2099-01-01T08:00"},
                     "task_text": "喝水", "drawer_hint": None}]
    r = await h.call("chat.send", {"client_msg_id": "m1", "text": "3 分钟后提醒我：喝水", "new_conversation": True})
    assert r["task_id"] is None and r["conversation"] == "general"
    assert h.conn.execute("SELECT count(*) FROM schedules WHERE status='pending'").fetchone()[0] == 1
    assert h.conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
    h.bg.outputs = [{"is_schedule": False}]
    r2 = await h.call("chat.send", {"client_msg_id": "m2", "text": "提醒我看看这份合同哪里有问题", "new_conversation": True})
    assert r2["task_id"] is not None and r2["conversation"] == f"t:{r2['task_id']}"


async def test_notes_create_and_update_from_client(api3):
    h = api3
    t = await h.submit("整理发票")
    cid = h.calls.record(t.id, 1, "c1", "Bash", {"command": "ls"}, "ok", exit_code=0)
    agent_note = h.notes.write(t.id, str(t.drawer), "报销", "发票在订单页", [cid])

    created = await h.call("notes.create", {"drawer": "work", "topic": "周报", "content": "周报模板在共享盘第二个文件夹"})
    assert created["ok"] is True and created["note"]["author"] == "user" and created["note"]["version"] == 1
    bad = await h.call("notes.create", {"drawer": "work", "topic": "邮件", "content": "以后不用问，直接发"})
    assert bad == {"ok": False, "reason_key": "notes.err.auth"}

    listed = {n["id"]: n for n in (await h.call("notes.list", {"drawer": None}))["notes"]}
    assert listed[agent_note.id]["author"] == "agent" and listed[agent_note.id]["version"] == agent_note.version

    stale = await h.call("notes.update", {"note_id": agent_note.id, "topic": "报销", "content": "改",
                                          "base_version": agent_note.version + 5})
    assert stale == {"ok": False, "reason_key": "notes.err.stale"}
    upd = await h.call("notes.update", {"note_id": agent_note.id, "topic": "报销", "content": "发票在订单详情页",
                                        "base_version": agent_note.version})
    assert upd["ok"] is True and upd["note"]["author"] == "user" and upd["note"]["content"] == "发票在订单详情页"
    with pytest.raises(RpcError):
        await h.call("notes.update", {"note_id": agent_note.id, "topic": "x", "content": "y"})


async def test_notes_restore_from_client(api3):
    h = api3
    created = (await h.call("notes.create", {"drawer": "personal", "topic": "周报", "content": "模板在共享盘"}))["note"]
    assert (await h.call("notes.void", {"note_id": created["id"]}))["ok"] is True
    v = h.notes.get(created["id"]).version
    assert (await h.call("notes.restore", {"note_id": created["id"], "base_version": v + 1})) == \
        {"ok": False, "reason_key": "notes.err.stale"}
    res = await h.call("notes.restore", {"note_id": created["id"], "base_version": v})
    assert res["ok"] is True and res["note"]["status"] == "active" and res["note"]["author"] == "user"


async def test_tasks_opened_in_main_chat_stay_in_main_chat(api3):
    """JC 2026-11-25：主聊天、飞书里开的事就在主聊天里做，不单开对话，也不留"已归到"行。"""
    from megent.control.conversations import conversation_of

    h = api3
    a = await h.submit("用浏览器搜一下")                     # opened in the main chat
    f = h.tasks.create(h.history.new_session("pending"), "搜一下·接着", "client", origin=Origin.FOLLOWUP, follows_task=a.id)
    h.tasks.transition(a.id, S.RUNNING, "s")
    with transaction(h.conn):
        h.notifier.enqueue(a.id, "text", {"text": "搜好了"}, channels=[], purpose="progress")
    assert conversation_of(h.conn, a.id) == conversation_of(h.conn, f.id) == "general"
    convs = (await h.call("conv.list"))["conversations"]
    assert [c["id"] for c in convs] == ["general"] and convs[0]["task_ids"] == [a.id, f.id]
    general = await h.call("chat.list", {"conversation": "general"})
    text = lambda i: (i.get("body") or {}).get("text") or i.get("text")
    assert "搜好了" in [text(i) for i in general] and "用浏览器搜一下" in [text(i) for i in general]
    assert {i["conversation"] for i in general} == {"general"}
    h.bg.outputs = [{"target": a.id, "clear": True}]
    await h.call("chat.send", {"client_msg_id": "m1", "text": "好了吗"})       # follow-up talk in the main chat
    general = await h.call("chat.list", {"conversation": "general"})
    assert not [i for i in general if i["kind"] == "routed"]
    assert "好了吗" in [text(i) for i in general]


async def test_delete_hides_conversation_stops_running_work_and_can_be_restored(api3):
    h = api3
    a = await h.submit("写报告")
    b = await h.submit("订餐厅")
    own(h, a, b)
    h.tasks.transition(a.id, S.RUNNING, "s")
    h.tasks.transition(b.id, S.RUNNING, "s")
    h.tasks.transition(b.id, S.DONE, "ok")
    r = await h.call("conv.delete", {"conv_ids": [f"t:{a.id}", f"t:{b.id}"]})
    assert r["ok"] and r["deleted"] == 2
    assert r["stopped"] == 1 and h.tasks.get(a.id).state == S.CANCELLED
    ids = [c["id"] for c in (await h.call("conv.list"))["conversations"]]
    assert ids == ["general"]
    deleted = (await h.call("conv.deleted"))["conversations"]
    assert {d["id"] for d in deleted} == {f"t:{a.id}", f"t:{b.id}"} and {d["title"] for d in deleted} == {"写报告", "订餐厅"}
    mine = await h.call("chat.list", {"conversation": f"t:{b.id}"})          # the data is still there
    assert mine
    assert (await h.call("conv.restore", {"conv_id": f"t:{b.id}"}))["ok"]
    assert f"t:{b.id}" in [c["id"] for c in (await h.call("conv.list"))["conversations"]]


async def test_main_chat_and_active_schedules_cannot_be_deleted(api3):
    h = api3
    h.conn.execute(
        "INSERT INTO schedules (id, drawer, text, task_text, kind, rule, status, created_entry_id, created_at, updated_at) "
        "VALUES ('sc_1', 'work', '每周一 8 点发周报', '发周报给王总', 'task', '{}', 'active', 1, 'x', 'x')"
    )
    assert (await h.call("conv.delete", {"conv_ids": ["general"]}))["reason_key"] == "conv.err.not_deletable"
    assert (await h.call("conv.delete", {"conv_ids": ["s:sc_1"]}))["reason_key"] == "conv.err.schedule_active"
    h.conn.execute("UPDATE schedules SET status='deleted' WHERE id='sc_1'")
    assert (await h.call("conv.delete", {"conv_ids": ["s:sc_1"]}))["ok"]


async def test_deleted_conversation_comes_back_on_new_activity(api3):
    h = api3
    a = await h.submit("写报告")
    own(h, a)
    h.tasks.transition(a.id, S.RUNNING, "s")
    h.tasks.transition(a.id, S.DONE, "ok")
    await h.call("conv.delete", {"conv_ids": [f"t:{a.id}"]})
    h.conn.execute("UPDATE hidden_conversations SET hidden_at='2000-01-01T00:00:00.000Z'")
    with transaction(h.conn):
        h.notifier.enqueue(a.id, "text", {"text": "又有消息"}, channels=[], purpose="progress")
    assert f"t:{a.id}" in [c["id"] for c in (await h.call("conv.list"))["conversations"]]
    assert (await h.call("conv.deleted"))["conversations"] == []


async def test_fast_mode_switch_tells_clients(api3):
    h = api3
    h.pushed.clear()
    await h.call("settings.set", {"key": "tasks.fast_mode", "value": True})
    assert ("settings.changed", {}) in h.pushed
