import pytest

from megent.db import transaction
from megent.drawers import Drawer
from megent.habits.profile import PROFILE_SCHEMA
from megent.outbox import Notifier
from megent.prompts.templates import load_default
from megent.skills.hint import SkillHints, same_kind_done
from megent.tasks.store import Origin


def profile(conn, task_id, deliverable="slides", drawer="work", task_type="document"):
    conn.execute(
        "INSERT INTO task_profiles (task_id, task_type, recipient, recipient_category, purpose, language,"
        " template_version, created_at, deliverable) VALUES (?, ?, NULL, NULL, 'report', 'zh', 'task-profile-3', 'x', ?)",
        (task_id, task_type, deliverable),
    )


@pytest.fixture
def env(conn, tasks, history):
    async def push(kind, data):
        pass

    notifier = Notifier(conn, lambda: [], push)

    def done_task(title, deliverable="slides", follows=None):
        t = tasks.create(
            history.new_session("x"),
            title,
            "client",
            drawer=Drawer.WORK,
            prompt_version="stage5-1",
            origin=Origin.FOLLOWUP if follows else Origin.USER,
            follows_task=follows,
        )
        conn.execute("UPDATE tasks SET state='done', delivered_at=? WHERE id=?", (f"2026-11-0{len(title)}", t.id))
        profile(conn, t.id, deliverable)
        return t

    return SkillHints(conn, notifier), done_task, conn


def test_same_kind_counts_chains_once(env):
    hints, done_task, conn = env
    a = done_task("a")
    done_task("a2", follows=a.id)
    done_task("b")
    done_task("c", deliverable="doc")
    assert len(same_kind_done(conn, a.id)) == 2


async def test_hint_once_after_three_and_never_after_decline(env):
    hints, done_task, conn = env
    a, b = done_task("a"), done_task("bb")
    await hints.on_unchanged(b.id)
    assert conn.execute("SELECT count(*) FROM outgoing WHERE body LIKE '%skill.export_footer_hint%'").fetchone()[0] == 0
    c = done_task("ccc")
    await hints.on_unchanged(c.id)
    await hints.on_unchanged(c.id)
    assert conn.execute("SELECT count(*) FROM outgoing WHERE body LIKE '%skill.export_footer_hint%'").fetchone()[0] == 1
    with transaction(conn):
        assert hints.decline_in_txn(c.id)
    assert conn.execute("SELECT status FROM skill_hints").fetchone() == ("declined",)


async def test_old_profiles_without_deliverable_ignored(env):
    hints, done_task, conn = env
    ts = [done_task(n, deliverable=None) for n in ("a", "bb", "ccc")]
    await hints.on_unchanged(ts[-1].id)
    assert conn.execute("SELECT count(*) FROM skill_hints").fetchone()[0] == 0


def test_profile_template_asks_deliverable():
    tpl = load_default("task_profile")
    assert tpl.version == "task-profile-3" and "deliverable" in tpl.system
    assert "deliverable" in PROFILE_SCHEMA["properties"] and "deliverable" not in PROFILE_SCHEMA["required"]
