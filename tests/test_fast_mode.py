import pytest

from megent.harness.turns import FAST_DROPPED_GROUPS, current_mode, followup_groups, task_groups
from megent.settings import CLIENT_WRITABLE_KEYS, InvalidSetting


def test_migration_adds_mode_column(conn):
    cols = {r[1]: (r[2], r[4]) for r in conn.execute("PRAGMA table_info(tasks)")}
    assert cols["mode"] == ("TEXT", "'normal'")


def test_create_stores_mode_and_config_reads_it(tasks, history):
    plain = tasks.create(history.new_session("p"), "普通", "client")
    fast = tasks.create(history.new_session("f"), "极速", "client", mode="fast")
    assert plain.mode == "normal" and tasks.config(plain.id).mode == "normal"
    assert tasks.get(fast.id).mode == "fast" and tasks.config(fast.id).mode == "fast"


def test_create_rejects_unknown_mode(tasks, history):
    with pytest.raises(ValueError):
        tasks.create(history.new_session("x"), "x", "client", mode="turbo")


def test_fast_mode_setting(settings):
    assert settings.get("tasks.fast_mode") is False
    assert "tasks.fast_mode" in CLIENT_WRITABLE_KEYS
    with pytest.raises(InvalidSetting):
        settings.set("tasks.fast_mode", "yes")
    assert current_mode(settings) == "normal"
    settings.set("tasks.fast_mode", True)
    assert current_mode(settings) == "fast"


def test_fast_groups_drop_flow_tools(settings):
    assert FAST_DROPPED_GROUPS == {"plan", "ask", "deliver", "notes"}
    normal = task_groups(settings, "stage5-2", "personal")
    fast = task_groups(settings, "stage5-2", "personal", mode="fast")
    assert fast == [g for g in normal if g not in FAST_DROPPED_GROUPS]
    assert {"files_and_shell", "memory", "install", "jobs", "skills"} <= set(fast)
    assert not FAST_DROPPED_GROUPS & set(fast)


def test_followup_groups_recompute_when_mode_differs(settings, tasks, history):
    fast_t = tasks.create(history.new_session("a"), "a", "client", prompt_version="stage5-2", mode="fast",
                          open_groups=task_groups(settings, "stage5-2", "personal", mode="fast"))
    cfg = tasks.config(fast_t.id)
    assert followup_groups(settings, cfg, "fast") == cfg.open_groups
    back = followup_groups(settings, cfg, "normal")
    assert back == task_groups(settings, "stage5-2", "personal") and "deliver" in back and "plan" in back


def test_mode_fixed_after_switch_flip(settings, tasks, history):
    settings.set("tasks.fast_mode", True)
    t = tasks.create(history.new_session("r"), "r", "client", mode=current_mode(settings))
    settings.set("tasks.fast_mode", False)
    assert tasks.config(t.id).mode == "fast" and tasks.get(t.id).mode == "fast"


# ---- Task 2：每个建任务的地方都记下当时的模式 ----

from megent.cards import CardService
from megent.control.intake import InboundMessage, Intake
from megent.db import transaction
from megent.harness.calls import ToolCallLog
from megent.harness.inbox import Inbox
from megent.harness.route import TaskRouter
from megent.harness.summary import TaskSummaries
from megent.notes.store import NoteStore
from megent.outbox import Notifier
from megent.schedules.runner import ScheduleRunner
from megent.tasks.store import Origin, TaskState


async def test_intake_records_current_mode(conn, home, tasks, history, settings):
    intake = Intake(conn, home, tasks, history, stop_all=None, wake=lambda: None)
    settings.set("tasks.fast_mode", True)
    fast = await intake.handle(InboundMessage("client", "m1", "明天天气", 1.0))
    cfg = tasks.config(fast.task_id)
    assert cfg.mode == "fast" and cfg.open_groups == task_groups(settings, cfg.prompt_version, "personal", mode="fast")
    settings.set("tasks.fast_mode", False)
    plain = await intake.handle(InboundMessage("client", "m2", "写周报", 2.0, force_new=True))
    assert tasks.config(plain.task_id).mode == "normal" and "deliver" in tasks.config(plain.task_id).open_groups


async def test_routed_followup_uses_current_mode(conn, home, tasks, history, settings):
    async def push(method, params):
        pass
    notifier = Notifier(conn, lambda: [], push)
    cards = CardService(conn, notifier, push)
    inbox = Inbox(conn, tasks, history, notifier, home, wake=lambda: None)
    router = TaskRouter(conn, tasks, history, cards, bg=None, notifier=notifier)
    intake = Intake(conn, home, tasks, history, stop_all=None, wake=lambda: None, task_router=router, inbox=inbox)
    settings.set("tasks.fast_mode", True)
    first = await intake.handle(InboundMessage("client", "f1", "hi", 1.0, force_new=True))
    assert tasks.get(first.task_id).mode == "fast"
    tasks.transition(first.task_id, TaskState.RUNNING, "start")
    tasks.transition(first.task_id, TaskState.DONE, "finished")
    settings.set("tasks.fast_mode", False)
    result = await intake.handle(InboundMessage("client", "f2", "再说说", 2.0, page_task=first.task_id))
    follow = tasks.get(result.task_id)
    assert follow.origin is Origin.FOLLOWUP and follow.mode == "normal"
    assert {"plan", "deliver"} <= set(tasks.config(follow.id).open_groups)


async def test_scheduled_task_records_current_mode(conn, home, tasks, history, settings, redactor):
    settings.set("tasks.fast_mode", True)
    runner = ScheduleRunner(conn, settings, None, tasks, history, Notifier(conn, lambda: [], None),
                            TaskSummaries(conn, tasks, history, None),
                            NoteStore(conn, redactor, ToolCallLog(conn)), None, lambda: None)
    with transaction(conn):
        tid = runner._new_task({"id": "sc_1", "drawer": "personal", "text": "每天早上报天气",
                                "task_text": "报一下今天的天气", "rev": 1})
    cfg = tasks.config(tid)
    assert cfg.mode == "fast" and "deliver" not in cfg.open_groups
