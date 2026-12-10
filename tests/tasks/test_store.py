import pytest
from megent.tasks.store import TaskState, IllegalTransition, StaleLease

def test_create_is_queued(new_task):
    t = new_task()
    assert t.id.startswith("t_") and t.state is TaskState.QUEUED and t.generation == 0

def test_illegal_transition_raises(new_task, tasks):
    t = new_task()
    with pytest.raises(IllegalTransition):
        tasks.transition(t.id, TaskState.DONE, "skip")

def test_terminal_states_are_final(new_task, tasks):
    t = new_task(); tasks.transition(t.id, TaskState.CANCELLED, "stop")
    with pytest.raises(IllegalTransition):
        tasks.transition(t.id, TaskState.RUNNING, "again")

def test_transitions_are_logged(new_task, tasks, conn):
    t = new_task(); tasks.transition(t.id, TaskState.RUNNING, "start")
    row = conn.execute("SELECT from_state, to_state, reason FROM task_events WHERE task_id=?", (t.id,)).fetchone()
    assert row == ("queued", "running", "start")

def test_old_lease_rejected(new_task, tasks):
    t = new_task(); tasks.transition(t.id, TaskState.RUNNING, "start")
    old = tasks.issue_lease(t.id); new = tasks.issue_lease(t.id)
    assert new.generation == old.generation + 1
    tasks.validate(new)
    with pytest.raises(StaleLease):
        tasks.validate(old)

def test_forged_token_rejected(new_task, tasks):
    t = new_task(); tasks.transition(t.id, TaskState.RUNNING, "start")
    l = tasks.issue_lease(t.id)
    with pytest.raises(StaleLease):
        tasks.validate(type(l)(l.task_id, l.generation, "forged"))

def test_invalidate_rejects_current(new_task, tasks):
    t = new_task(); tasks.transition(t.id, TaskState.RUNNING, "start")
    l = tasks.issue_lease(t.id); tasks.invalidate(t.id)
    with pytest.raises(StaleLease):
        tasks.validate(l)

def test_terminal_task_rejects_lease(new_task, tasks):
    t = new_task(); tasks.transition(t.id, TaskState.RUNNING, "start")
    l = tasks.issue_lease(t.id); tasks.transition(t.id, TaskState.DONE, "ok")
    with pytest.raises(StaleLease):
        tasks.validate(l)

def test_queued_is_oldest_first_and_active_excludes_terminal(new_task, tasks):
    a, b = new_task("a"), new_task("b")
    assert tasks.queued()[0].id == a.id
    tasks.transition(a.id, TaskState.CANCELLED, "x")
    assert [t.id for t in tasks.active()] == [b.id]
    assert [t.id for t in tasks.queued()] == [b.id]

def test_any_unfinished_state_can_fail(new_task, tasks):
    q = new_task("q"); tasks.transition(q.id, TaskState.FAILED, "internal_error:OSError")      # 还没开始就出错
    p = new_task("p"); tasks.transition(p.id, TaskState.RUNNING, "start"); tasks.transition(p.id, TaskState.PAUSED, "pause")
    tasks.transition(p.id, TaskState.FAILED, "internal_error:OSError")
    assert tasks.get(q.id).state is TaskState.FAILED and tasks.get(p.id).state is TaskState.FAILED

def test_default_config(new_task, tasks):
    cfg = tasks.config(new_task().id)
    assert cfg.slot == "work" and cfg.prompt_version == "stage0-1" and cfg.open_groups == ["files_and_shell"]

def test_title_and_final_text_redacted(new_task, tasks, conn):
    key = "sk-ant-api03-" + "a" * 40
    t = new_task(title=f"key {key}")
    tasks.set_final_text(t.id, f"done {key}")
    row = conn.execute("SELECT title, final_text FROM tasks WHERE id=?", (t.id,)).fetchone()
    assert key not in "".join(row) and row[0] == "key [已脱敏:anthropic]"

def test_interrupted_lists_running_only(new_task, tasks):
    a, b, c = new_task("a"), new_task("b"), new_task("c")
    tasks.transition(a.id, TaskState.RUNNING, "start"); tasks.transition(c.id, TaskState.CANCELLED, "x")
    assert [t.id for t in tasks.interrupted()] == [a.id]


from megent.drawers import Drawer

def test_create_with_drawer_and_config(tasks, history):
    t = tasks.create(history.new_session("pending"), "x", "client", drawer=Drawer.WORK, drawer_basis="said",
                     project="2026 网络安全审计")
    assert (t.drawer, t.drawer_basis, t.project) == (Drawer.WORK, "said", "2026 网络安全审计")
    cfg = tasks.config(t.id)
    assert cfg.drawer is Drawer.WORK and cfg.project == "2026 网络安全审计"

def test_session_kind(history, conn):
    s = history.new_session("cm_1", kind="copy_me")
    assert conn.execute("SELECT kind FROM sessions WHERE id=?", (s,)).fetchone()[0] == "copy_me"
