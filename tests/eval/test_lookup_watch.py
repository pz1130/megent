from datetime import datetime

from megent.control.runner import TaskRunner
from megent.eval.lookup_watch import LookupWatch
from megent.harness.calls import ToolCallLog
from megent.harness.limits import LOOKUP_WINDOW
from megent.outbox import render_text
from megent.tasks.store import TaskState
from megent.tools.registry import ToolRegistry


def finished(tasks, history, calls, model, *, tool="Bash", outcome="ok", prompt="stage2-1", at=None):
    task = tasks.create(history.new_session("p"), "Write a report", "client", prompt_version=prompt)
    tasks.set_work_model(task.id, model)
    if at is not None:
        tasks.conn.execute("UPDATE tasks SET created_at=? WHERE id=?", (at, task.id))
    calls.record(task.id, 1, "c", tool, {}, outcome)
    tasks.transition(task.id, TaskState.RUNNING, "started")
    tasks.transition(task.id, TaskState.DONE, "delivered")
    return task


def test_lookup_declines_after_switch_and_changes_next_prompt(conn, settings, tasks, history, home):
    calls = ToolCallLog(conn)
    lookup = LookupWatch(conn, settings)
    for _ in range(LOOKUP_WINDOW):
        finished(tasks, history, calls, "previous/work", tool="SearchMemory")
    lookup.start("previous/work", "candidate/work")
    for _ in range(LOOKUP_WINDOW - 1):
        finished(tasks, history, calls, "candidate/work", tool="SearchHistory", outcome="refused")
    assert lookup.check() is None
    task = finished(tasks, history, calls, "candidate/work")
    assert lookup.check() == "lookup_first"
    assert settings.get("prompts.lookup_first") is True
    assert render_text(lookup.told_line(task.id)).startswith("以后先查记忆再动手")
    assert lookup.told_line(task.id) is None

    runner = TaskRunner(home, tasks, history, settings, None, None, ToolRegistry(), None, None)
    queued = tasks.create(history.new_session("p"), "Write a new report", "client", prompt_version="stage2-1")
    bootstrap = runner._bootstrap(queued.id, tasks.issue_lease(queued.id))
    assert "必须先用 SearchMemory" in bootstrap["system_prompt"]


def test_lookup_counts_only_new_completed_harness_tasks_for_the_candidate(conn, settings, tasks, history):
    timestamp = "2026-11-19T12:05:00.125Z"
    clock = datetime.fromisoformat(timestamp).timestamp()
    calls = ToolCallLog(conn)
    lookup = LookupWatch(conn, settings, clock=lambda: clock)
    finished(tasks, history, calls, "candidate/work", tool="SearchMemory", at=timestamp)
    watch_id = lookup.start("previous/work", "candidate/work")
    for _ in range(LOOKUP_WINDOW - 1):
        finished(tasks, history, calls, "candidate/work", tool="SearchMaterials", at=timestamp)
    finished(tasks, history, calls, "candidate/work", prompt="stage1-1", at=timestamp)
    finished(tasks, history, calls, "different/work", at=timestamp)
    assert lookup.check() is None
    last = finished(tasks, history, calls, "candidate/work", tool="SearchHistory", at=timestamp)
    calls.record(last.id, 1, "again", "SearchMemory", {}, "ok")
    assert lookup.ratio([last.id]) == 1
    assert lookup.ratio([]) is None
    assert lookup.check() == "unchanged"
    assert conn.execute("SELECT new_ratio FROM lookup_watch WHERE id=?", (watch_id,)).fetchone() == (1,)
    assert settings.get("prompts.lookup_first") is False
