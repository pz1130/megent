# tests/harness/test_pause.py
import pytest
from megent.harness.pause import PauseService
from megent.harness.resume import Resumer
from megent.harness.scheduler import LaneScheduler
from megent.models.gateway import ModelFatal, ModelUnavailable
from megent.models.background import BackgroundModel
from megent.outbox import Notifier, render_text
from megent.tasks.store import TaskState as S
from tests.fakes import FakeKeychain, UsageModel

@pytest.fixture
def env(conn, tasks, history, settings):
    said = []
    async def push(m, p):
        if m == "chat.appended": said.append(render_text(p["item"]["body"]))
    n = Notifier(conn, lambda: [], push)
    ps = PauseService(conn, tasks, settings, n, wake=lambda: None)
    return ps, said

def mk(tasks, history, title, state=None):
    t = tasks.create(history.new_session("pending"), title, "client")
    if state:
        tasks.transition(t.id, state, "s")
    return t

async def test_pause_all_then_continue_restores_and_keeps_single_pauses(env, tasks, history, settings):
    ps, said = env
    a = mk(tasks, history, "a", S.RUNNING); b = mk(tasks, history, "b")
    c = mk(tasks, history, "c"); await ps.pause_task(c.id)
    await ps.pause_all()
    assert ps.is_paused_all() and tasks.get(a.id).state is S.PAUSED and tasks.get(b.id).state is S.PAUSED
    await ps.continue_all()
    assert not ps.is_paused_all()
    assert tasks.get(a.id).state is S.QUEUED and tasks.get(b.id).state is S.QUEUED
    assert tasks.get(c.id).state is S.PAUSED                           # 单独暂停的仍然暂停
    assert "已全部暂停" in said[1] and said[-1] == "已恢复。"

async def test_pause_survives_restart_and_only_continue_lifts_it(env, conn, tasks, history, settings, stack):
    ps, said = env
    a = mk(tasks, history, "a", S.RUNNING)
    await ps.pause_all()
    await Resumer(conn, tasks, history).continue_interrupted("控制服务重启")
    assert tasks.get(a.id).state is S.PAUSED and ps.is_paused_all()
    sched = LaneScheduler(tasks, settings, run_one=None)
    assert sched.pick() is None

async def test_no_automatic_signal_lifts_pause(env, tasks, history):
    """暂停解除只有 continue_*：源码里除了 pause.py，没有别处调 unpause。"""
    import pathlib, re
    src = pathlib.Path(__file__).resolve().parents[2] / "src" / "megent"
    callers = [p for p in src.rglob("*.py") if re.search(r"\.unpause\(", p.read_text(encoding="utf-8"))]
    assert [p.name for p in callers] == ["pause.py"]

async def test_continue_one_task_while_all_paused_says_so_and_changes_nothing(env, tasks, history, settings):
    """全部暂停 → "继续 a"：回复要和实际一致——不能说"接着做"，任务和全局暂停都不动。"""
    ps, said = env
    a = mk(tasks, history, "a", S.RUNNING)
    await ps.pause_all()
    assert await ps.continue_task(a.id) is False
    assert ps.is_paused_all() and tasks.get(a.id).state is S.PAUSED
    assert "现在是全部暂停" in said[-1] and "接着做" not in said[-1]
    assert LaneScheduler(tasks, settings, run_one=None).pick() is None
    await ps.continue_all()
    assert tasks.get(a.id).state is S.QUEUED

async def test_single_paused_task_resumed_by_plain_continue(env, tasks, history):
    ps, said = env
    c = mk(tasks, history, "c"); await ps.pause_task(c.id)
    await ps.continue_all()
    assert tasks.get(c.id).state is S.QUEUED

async def test_leftover_budget_pause_is_lifted_by_continue(conn, tasks, history, settings):
    """以前额度用完会全部暂停；现在不设上限了，"继续"直接放开"""
    async def push(m, p): pass
    ps = PauseService(conn, tasks, settings, Notifier(conn, lambda: [], push), wake=lambda: None)
    a = mk(tasks, history, "a")
    await ps.pause_all(by="system", reason="budget_exhausted")
    assert await ps.continue_all() == "task.continued.all" and tasks.get(a.id).state is S.QUEUED

async def test_pause_all_stops_background_model_calls(conn, settings, redactor):
    settings.set("models.providers", [{"id": "anthropic", "kind": "anthropic", "context_size": 100000, "base_url": None}])
    settings.set("models.slots", {"work": {"provider": "anthropic", "model": "m"}, "background": None, "screen": None})
    model = UsageModel([("ok", [])])
    bg = BackgroundModel(conn, settings, FakeKeychain({"model:anthropic": "k" * 20}), redactor,
                         model_factory=lambda cfg, name, key, **kw: model)
    settings.set("system.paused_all", {"by": "user", "reason": "pause_all", "at": "x"})
    with pytest.raises(ModelUnavailable) as e:
        await bg.complete("extract:1", "extract-1", "s", "u")
    assert e.value.cause == "paused" and model.calls == []

async def test_pause_by_name_and_stop_by_name(harness2_inbox):
    h = harness2_inbox
    a = await h.submit("审计邮件总结")
    h.tasks.transition(a.id, S.RUNNING, "s")
    await h.say("暂停审计那个")
    assert h.tasks.get(a.id).state is S.PAUSED
    await h.say("继续审计那个")
    assert h.tasks.get(a.id).state is S.QUEUED
    await h.say("停审计那个")
    assert h.tasks.get(a.id).state is S.CANCELLED
    await h.say("暂停周报那个")
    assert "没找到叫\"周报\"的任务" in [render_text(i["body"]) for i in h.outgoing if i.get("body")][-1]


async def test_budget_and_cap_callbacks_and_schedule_report(env, tasks, history):
    ps, said = env
    a = mk(tasks, history, "cap")
    b = mk(tasks, history, "individual")
    await ps.pause_task(a.id, by="system", reason="cap_cost")
    await ps.pause_task(a.id)  # The user's reason now hides the original cap.
    await ps.pause_task(b.id)
    calls = []
    ps.on_cap_continue = lambda tid, cap: calls.append((tid, cap))
    async def missed():
        calls.append("missed")
        raise RuntimeError("unavailable")
    ps.after_continue_all = missed
    ps.wake = lambda: calls.append("wake")
    await ps.pause_all()
    await ps.continue_all()
    assert calls == ["wake", "missed"]
    assert await ps.continue_task(a.id, 50)
    assert calls[-2:] == [(a.id, 50), "wake"]
    assert tasks.get(b.id).state is S.PAUSED


async def test_ambiguous_selective_stop_and_redelivery(harness2_inbox):
    h = harness2_inbox
    a = await h.submit("审计一")
    b = await h.submit("审计二")
    await h.say("停审计那个")
    card = next(c for c in h.cards.open_cards() if c.kind == "route_which")
    assert {o.id for o in card.options} == {a.id, b.id}
    assert (await h.cards.answer(card.id, a.id, "client")).accepted
    assert not (await h.cards.answer(card.id, b.id, "feishu")).accepted
    assert h.tasks.get(a.id).state is S.CANCELLED and h.tasks.get(b.id).state is S.QUEUED
    assert h.conn.execute("SELECT count(*) FROM stop_requests WHERE finished_at IS NOT NULL").fetchone()[0] == 1
    assert not h.pause.is_paused_all()


async def test_single_stop_restart_uses_targeted_confirmation(harness2_inbox):
    h = harness2_inbox
    a = await h.submit("target")
    b = await h.submit("other")
    stop = h.commands.stop
    stop.record_task_in_txn(a.id, "client")
    assert await stop.resume_unfinished(True) == 1
    assert h.tasks.get(b.id).state is S.QUEUED
    import json
    bodies = [json.loads(row[0]) for row in h.conn.execute("SELECT body FROM outgoing")]
    assert [x["text_key"] for x in bodies if x.get("text_key", "").startswith("stop.")] == ["stop.one_confirmed"]


@pytest.mark.parametrize("blocked_error", [ModelUnavailable(cause="paused", text_key="task.paused.all", params={}),
                                           ModelFatal(cause="locked", text_key="health.keychain_locked", params={}),
                                           OSError("unavailable")])
async def test_continue_passes_a_blocked_pending_operation(harness2_inbox, monkeypatch, blocked_error):
    h = harness2_inbox
    await h.say("暂停")
    rid = h.conn.execute("INSERT INTO routed_ops(channel,external_id,kind,groups,session_id,entry_id,status,"
                         "created_at) VALUES('client','pending-model','overview','{}','old',1,'pending','x')"
                         ).lastrowid
    run = h.router._run
    async def blocked(op_id):
        if op_id == rid:
            raise blocked_error
        await run(op_id)
    monkeypatch.setattr(h.router, "_run", blocked)
    await h.say("继续")
    assert not h.pause.is_paused_all()
    assert h.conn.execute("SELECT status FROM routed_ops WHERE id=?", (rid,)).fetchone()[0] == "pending"


async def test_control_verbs_preserve_conversational_input(harness2_inbox):
    h = harness2_inbox
    await h.submit("审计")
    assert h.commands.classify("停审计").kind == "stop_one"
    assert h.commands.classify("暂停周报那个").kind == "pause"
    for text in ("继续把第三节展开", "继续上次", "continue with the summary", "continue where we left off",
                 "stop using bullet points"):
        assert h.commands.classify(text) is None


async def test_global_stop_waits_for_extra_stopper_during_selective_stop(harness2_inbox):
    import asyncio
    h = harness2_inbox
    target = await h.submit("archived")
    h.tasks.transition(target.id, S.CANCELLED, "already cancelled")
    collecting, release = asyncio.Event(), asyncio.Event()
    async def collect():
        collecting.set()
        await release.wait()
        return []
    ctl = h.commands.stop
    ctl._extra_stoppers.append(collect)
    global_stop = asyncio.create_task(ctl.stop_all("client"))
    await collecting.wait()
    try:
        await ctl.stop_task(target.id, "client")
        assert h.conn.execute("SELECT finished_at FROM stop_requests WHERE via='client'").fetchone() == (None,)
    finally:
        release.set()
        await global_stop
    assert [key for key, in h.conn.execute("SELECT json_extract(body,'$.text_key') FROM outgoing ORDER BY id")
            if key in ("stop.requested", "stop.confirmed")] == ["stop.requested", "stop.confirmed"]


async def test_takeover_reason_not_released_by_plain_continue(harness2_inbox):
    h = harness2_inbox
    tid = (await h.submit("电脑任务")).id
    h.tasks.transition(tid, S.RUNNING, "start")
    svc = h.commands.pause
    assert await svc.pause_task(tid, by="user", reason="computer_takeover")
    assert not await svc.continue_task(tid)
    assert await svc.continue_all() == "task.nothing_paused"
    assert h.tasks.get(tid).state is S.PAUSED
