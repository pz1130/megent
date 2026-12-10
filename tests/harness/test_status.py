# tests/harness/test_status.py
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from megent.cards import CardOption, CardService
from megent.harness.ask import QUESTION_CARD
from megent.harness.plan import PlanStore
from megent.harness.status import StatusReport, waiting_text
from megent.i18n import set_default_lang
from megent.models.gateway import ModelUnavailable
from megent.outbox import Notifier, OutboxStore, render_text
from megent.schedules.quiet import hold_for
from megent.tasks.store import Origin, TaskState as S

TZ = ZoneInfo("Asia/Shanghai")


def test_status_lines_and_idle(conn, tasks, history):
    plans = PlanStore(conn)
    rep = StatusReport(conn, tasks, plans)
    assert render_text(rep.text()) == "现在没有在做的事。"
    a = tasks.create(history.new_session("p"), "审计邮件", "client")
    tasks.transition(a.id, S.RUNNING, "s")
    plans.save(a.id, [{"text": "读邮件", "done": True}, {"text": "起草", "done": False}])
    b = tasks.create(history.new_session("p"), "周报", "client")
    tasks.pause(b.id, "user", "user")
    text = render_text(rep.text())
    assert "【审计邮件】正在做，第 1/2 步：起草" in text
    assert "【周报】已暂停，第 0/0 步：（还没有计划）" in text
    assert "暂停中，等你发\"继续\"：周报" in text


def test_waiting_text_for_system_pause(conn, tasks, history):
    t = tasks.create(history.new_session("p"), "跑数据", "client")
    tasks.pause(t.id, "system", "cap_tool_calls")
    assert waiting_text(conn, tasks.get(t.id)) == "暂停中（撞到上限）：跑数据"


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("budget_exhausted", "暂停中（预算用完）：任务"),
        ("cap_cost", "暂停中（撞到上限）：任务"),
        ("cap_minutes", "暂停中（撞到上限）：任务"),
        ("cap_tool_calls", "暂停中（撞到上限）：任务"),
        ("model_failing", "暂停中（模型出错）：任务"),
        ("config_missing", "暂停中（缺配置）：任务"),
        ("custom_reason", "暂停中（custom_reason）：任务"),
    ],
)
def test_waiting_text_for_all_system_pause_reasons(conn, tasks, history, reason, expected):
    t = tasks.create(history.new_session("p"), "任务", "client")
    tasks.pause(t.id, "system", reason)
    assert waiting_text(conn, tasks.get(t.id)) == expected


def test_waiting_text_terminal_after_pause_is_none(conn, tasks, history):
    t = tasks.create(history.new_session("p"), "取消的任务", "client")
    tasks.pause(t.id, "user", "user")
    tasks.transition(t.id, S.CANCELLED, "stop")
    assert waiting_text(conn, tasks.get(t.id)) is None


async def test_waiting_text_cards_priority_and_truncation(conn, tasks, history):
    async def push(m, p):
        pass

    notifier = Notifier(conn, lambda: [], push)
    cards = CardService(conn, notifier, push)
    t = tasks.create(history.new_session("p"), "回审计邮件", "client")
    assert waiting_text(conn, tasks.get(t.id)) is None

    # Open non-question card belonging to the task (first 40 chars, newlines flattened)
    long_prompt = "请确认这条习惯：\n" + "甲" * 50
    c_other = await cards.create(t.id, "habit", {"text": long_prompt}, [CardOption(id="a", label="A")])
    got = waiting_text(conn, tasks.get(t.id))
    assert got == "等你点：" + ("请确认这条习惯： " + "甲" * 50)[:40]

    # Open question card takes priority over other open cards and over paused state
    tasks.pause(t.id, "user", "user")
    long_q = "第一行问题\n" + "乙" * 50
    c_q = await cards.create(
        t.id,
        QUESTION_CARD,
        {"text": "完整卡片提示不应盖过问题原文"},
        [CardOption(id="o1", label="选一")],
        data={"question": long_q},
    )
    assert waiting_text(conn, tasks.get(t.id)) == "等你回答：" + ("第一行问题 " + "乙" * 50)[:40]

    # Void the question card -> falls back to the other open card
    await cards.void_ids([c_q])
    assert waiting_text(conn, tasks.get(t.id)) == "等你点：" + ("请确认这条习惯： " + "甲" * 50)[:40]

    # Question card without data["question"] falls back to rendered prompt
    c_q2 = await cards.create(t.id, QUESTION_CARD, {"text": "用哪个模板？"}, [CardOption(id="a", label="A")])
    assert waiting_text(conn, tasks.get(t.id)) == "等你回答：用哪个模板？"

    # Once all open cards are resolved, falls back to paused waiting text
    await cards.answer(c_q2, "a", "client")
    await cards.answer(c_other, "a", "client")
    assert waiting_text(conn, tasks.get(t.id)) == "暂停中，等你发\"继续\"：回审计邮件"

    # AskService-shaped question card prefers redacted prompt question over raw data and omits task prefix
    c_ask = await cards.create(
        t.id,
        QUESTION_CARD,
        {
            "parts": [
                {"text_key": "question.card", "params": {"title": "回审计邮件", "question": "密钥 [已隐藏] 对吗？"}},
                {"text_key": "question.free_text"},
            ]
        },
        [CardOption(id="o1", label="是")],
        data={"question": "密钥 sk-secret-raw 对吗？"},
    )
    assert waiting_text(conn, tasks.get(t.id)) == "等你回答：密钥 [已隐藏] 对吗？"
    await cards.void_ids([c_ask])

    # StuckWatch-shaped question card renders the stuck prompt part without the free_text footer
    c_stuck = await cards.create(
        t.id,
        QUESTION_CARD,
        {
            "parts": [
                {
                    "text_key": "question.stuck",
                    "params": {"n": 2, "step": "查表", "tries": "Bash (出错)", "advice": "换个办法"},
                },
                {"text_key": "question.free_text"},
            ]
        },
        [CardOption(id="continue", label_key="question.stuck.option_continue")],
        data={"question": "old", "stuck": True},
    )
    assert waiting_text(conn, tasks.get(t.id)) == "等你回答：卡在第 2 步：查表。试过：Bash (出错)。我建议：换个办法"
    await cards.void_ids([c_stuck])


async def test_status_ordering_plan_edge_cases_and_english(conn, tasks, history):
    async def push(m, p):
        pass

    notifier = Notifier(conn, lambda: [], push)
    cards = CardService(conn, notifier, push)
    plans = PlanStore(conn)
    rep = StatusReport(conn, tasks, plans)

    # Create in reverse order of expected display: paused, waiting, queued, verifying, running, done
    t_paused = tasks.create(history.new_session("p"), "T-paused", "client")
    tasks.pause(t_paused.id, "user", "user")

    t_wait = tasks.create(history.new_session("p"), "T-wait", "client")
    tasks.transition(t_wait.id, S.RUNNING, "s")
    await cards.create(t_wait.id, QUESTION_CARD, {"text": "Pick one?"}, [CardOption(id="a", label="A")])
    tasks.transition(t_wait.id, S.WAITING_ANSWER, "ask")
    plans.save(t_wait.id, [])

    t_queued = tasks.create(history.new_session("p"), "T-queued", "client")

    t_verify = tasks.create(history.new_session("p"), "T-verify", "client")
    tasks.transition(t_verify.id, S.RUNNING, "s")
    tasks.transition(t_verify.id, S.VERIFYING, "v")
    plans.save(t_verify.id, [{"text": "Step A", "done": True}, {"text": "Step B", "done": True}])

    t_run = tasks.create(history.new_session("p"), "T-run", "client")
    tasks.transition(t_run.id, S.RUNNING, "s")
    plans.save(t_run.id, [{"text": "Draft", "done": False}, {"text": "Review", "done": False}])

    t_done = tasks.create(history.new_session("p"), "T-done", "client")
    tasks.transition(t_done.id, S.RUNNING, "s")
    tasks.transition(t_done.id, S.DONE, "ok")

    zh_text = render_text(rep.text())
    lines = zh_text.splitlines()
    assert lines[0] == "正在做的："
    assert "T-done" not in zh_text
    idx = lambda name: next(i for i, line in enumerate(lines) if f"【{name}】" in line)
    assert idx("T-run") < idx("T-verify") < idx("T-queued") < idx("T-wait") < idx("T-paused")
    assert "【T-run】正在做，第 0/2 步：Draft" in zh_text
    assert "【T-verify】在核对结果，第 2/2 步：（步骤已全部完成）" in zh_text
    assert "【T-wait】等你回答，第 0/0 步：（还没有计划）" in zh_text
    assert "等你回答：Pick one?" in zh_text

    # Switch to English: everything renders cleanly in English
    set_default_lang("en")
    try:
        en_text = render_text(rep.text())
        assert en_text.splitlines()[0] == "In progress:"
        assert "[T-run] Working on it, step 0/2: Draft" in en_text
        assert "[T-verify] Checking results, step 2/2: (all steps done)" in en_text
        assert "[T-queued] Queued, step 0/0: (no plan yet)" in en_text
        assert "Waiting for your answer: Pick one?" in en_text
        assert 'Paused, waiting for "continue": T-paused' in en_text
        assert not any("\u4e00" <= ch <= "\u9fff" for ch in en_text)
    finally:
        set_default_lang("zh-Hans")


async def test_what_doing_command_when_all_paused_and_blocked(harness2_inbox, monkeypatch):
    h = harness2_inbox
    h.commands.status = StatusReport(h.conn, h.tasks, h.plans)

    a = await h.submit("整理审计材料")
    h.tasks.transition(a.id, S.RUNNING, "s")
    h.plans.save(a.id, [{"text": "收集", "done": True}, {"text": "汇总", "done": False}])

    # Pause everything and insert an earlier pending op that is blocked because everything is paused
    await h.say("暂停")
    assert h.pause.is_paused_all()
    blocked_id = h.conn.execute(
        "INSERT INTO routed_ops(channel,external_id,kind,groups,session_id,entry_id,status,created_at) "
        "VALUES('client','blocked-1','overview','{}','old',1,'pending','x')"
    ).lastrowid
    orig_run = h.router._run

    async def run_with_block(op_id):
        if op_id == blocked_id:
            raise ModelUnavailable(cause="paused", text_key="task.paused.all", params={})
        await orig_run(op_id)

    monkeypatch.setattr(h.router, "_run", run_with_block)

    # Asking "在干嘛？" should work with zero model calls even while paused and behind a blocked op
    before_calls = list(h.model.calls)
    before_bg = h.bg.calls if hasattr(h.bg, "calls") else None
    res = await h.say("在干嘛？")
    assert res.task_id is None
    assert h.model.calls == before_calls
    if before_bg is not None:
        assert h.bg.calls == before_bg

    replies = [render_text(item["body"]) for item in h.outgoing if item.get("body")]
    assert "【整理审计材料】已暂停，第 1/2 步：汇总" in replies[-1]
    assert "暂停中，等你发\"继续\"：整理审计材料" in replies[-1]
    # Earlier blocked op remains pending; what_doing op is done
    assert h.conn.execute("SELECT status FROM routed_ops WHERE id=?", (blocked_id,)).fetchone()[0] == "pending"

    # English phrasing also works
    await h.say("What are you doing?")
    replies2 = [render_text(item["body"]) for item in h.outgoing if item.get("body")]
    assert len(replies2) == len(replies) + 1
    assert "【整理审计材料】" in replies2[-1]

    # Replaying an already-done what_doing op_id does not emit a duplicate status reply
    done_op = h.conn.execute(
        "SELECT id FROM routed_ops WHERE kind='what_doing' AND status='done' ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    from megent.control.router import Routed
    await h.commands.handle(Routed("what_doing", {}), "在干嘛？", [], "feishu", 0, None, None, f"op:{done_op}")
    replies3 = [render_text(item["body"]) for item in h.outgoing if item.get("body")]
    assert len(replies3) == len(replies2)

    # Without commands.status wired, classify ignores what_doing
    h.commands.status = None
    assert h.commands.classify("在干嘛？") is None


async def test_what_doing_during_quiet_hours_sees_scheduled_task_immediately(harness2_inbox, monkeypatch):
    monkeypatch.setattr("megent.schedules.quiet.local_tz", lambda: TZ)
    h = harness2_inbox
    h.commands.status = StatusReport(h.conn, h.tasks, h.plans)
    night = datetime(2026, 11, 16, 23, 30, tzinfo=TZ).timestamp()
    h.notifier.clock = lambda: night
    h.notifier.enabled_channels = lambda: ["feishu"]
    h.notifier.hold_for = lambda tid, purpose, now, schedule_id=None: hold_for(
        h.conn, h.settings, tid, purpose, now, schedule_id
    )

    sch = h.tasks.create(h.history.new_session("p"), "夜间周报", "schedule", origin=Origin.SCHEDULED)
    h.tasks.transition(sch.id, S.RUNNING, "s")
    h.plans.save(sch.id, [{"text": "汇总数据", "done": False}])
    # Scheduled task progress is held during quiet hours
    held_oid = h.notifier.enqueue(sch.id, "text", {"text": "夜间进度"}, purpose="progress")
    await h.notifier.announce(held_oid)
    store = OutboxStore(h.conn, clock=lambda: night)
    assert store.pending_groups("feishu") == []

    # User asks "在干嘛" during quiet hours -> replied immediately and shows the scheduled task
    await h.say("在干嘛")
    replies = [render_text(item["body"]) for item in h.outgoing if item.get("body")]
    assert "【夜间周报】正在做，第 0/1 步：汇总数据" in replies[-1]
    outbox_ids = [item.outgoing_id for group in store.pending_groups("feishu") for item in group]
    assert len(outbox_ids) == 1 and held_oid not in outbox_ids
