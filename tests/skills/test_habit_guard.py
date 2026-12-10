import pytest

from megent.drawers import Drawer
from megent.habits.observe import HabitObserver
from megent.habits.profile import TaskProfiler
from megent.history.store import EntryKind as K
from megent.mail.learn import DraftsOut
from megent.skills.hint import used_foreign_skill, used_line_for
from megent.tasks.store import Origin
from tests.fakes import FakeBg
from tests.habits.test_observe import PROFILE

DIFF = [{"aspect": "length", "observed": "一页以内", "supports_habit": None, "against_habit": None}]


@pytest.fixture
def env(conn, history, tasks, settings, redactor):
    bg = FakeBg([PROFILE])
    prof = TaskProfiler(conn, history, bg)
    obs = HabitObserver(conn, history, prof, bg, settings)
    t = tasks.create(history.new_session("pending"), "做 PPT", "client", drawer=Drawer.WORK, prompt_version="stage5-1")
    history.append(t.session_id, K.USER_MESSAGE, {"text": "帮我做季度汇报 PPT"}, role="user", channel="client")
    conn.execute(
        "INSERT INTO habits (record_id, drawer, task_type, aspect, evidence, created_at)"
        " VALUES ('m_h1','work','email','length',3,'x')"
    )
    conn.execute(
        "INSERT INTO memory_records (id, version, type, content, drawer, block, status, created_at, updated_at)"
        " VALUES ('m_h1', 1, 'habit', '一页讲一件事', 'work', 'speaking', 'active', 'x', 'x')"
    )
    conn.execute("INSERT INTO context_ledger VALUES (?, 'habit', 'm_h1', 'x')", (t.id,))
    return bg, prof, obs, t, DraftsOut(conn, redactor), conn


def use(conn, task_id, from_others=1, tool="SkillCopy", name="ppt-maker"):
    conn.execute(
        "INSERT INTO skill_uses (task_id, skill_id, tree_sha256, tool, name, origin, from_others, at)"
        " VALUES (?, 's_00000001', 'h', ?, ?, 'url', ?, 'x')",
        (task_id, tool, name, from_others),
    )


@pytest.mark.parametrize("tool", ["SkillRead", "SkillCopy"])
async def test_unchanged_not_observed_when_foreign_skill_used(env, tool):
    bg, prof, obs, t, drafts, conn = env
    await prof.ensure(t)
    use(conn, t.id, tool=tool)
    d = drafts.file(t.id, "work", "季度汇报.pptx", "fp")
    drafts.close(d, "unchanged", final_ref="9")
    await obs.run_once()
    assert conn.execute("SELECT count(*) FROM habit_observations").fetchone()[0] == 0
    assert conn.execute("SELECT observed FROM drafts_out WHERE id=?", (d,)).fetchone() == (1,)


async def test_own_skill_does_not_suppress(env):
    bg, prof, obs, t, drafts, conn = env
    await prof.ensure(t)
    use(conn, t.id, from_others=0)
    d = drafts.mail(t.id, "work", "qq", "d@q", None, ["wang@b.com"], "x", "y")
    drafts.close(d, "unchanged", final_ref="9")
    await obs.run_once()
    assert conn.execute("SELECT source FROM habit_observations").fetchone() == ("unchanged",)


async def test_parent_chain_use_counts_and_survives_skill_deletion(env, tasks, history):
    bg, prof, obs, t, drafts, conn = env
    await prof.ensure(t)
    use(conn, t.id)
    child = tasks.create(
        history.new_session("pending"),
        "做 PPT·接着",
        "client",
        drawer=Drawer.WORK,
        prompt_version="stage5-1",
        origin=Origin.FOLLOWUP,
        follows_task=t.id,
    )
    assert used_foreign_skill(conn, child.id)
    await prof.ensure(child)
    d = drafts.file(child.id, "work", "季度汇报 v2.pptx", "fp2")
    drafts.close(d, "unchanged", final_ref="10")
    await obs.run_once()
    assert conn.execute("SELECT count(*) FROM habit_observations").fetchone()[0] == 0


async def test_changed_part_still_observed(env):
    bg, prof, obs, t, drafts, conn = env
    await prof.ensure(t)
    use(conn, t.id)
    bg.outputs = [{"observations": DIFF}]
    d = drafts.mail(t.id, "work", "qq", "d@q", None, ["wang@b.com"], "x", "我们那版")
    drafts.close(d, "compared", final_ref="9", final_body="Alex 改过的版本")
    await obs.run_once()
    assert conn.execute("SELECT source FROM habit_observations").fetchone() == ("mail_diff",)


def test_footer_line(conn, new_task):
    t = new_task()
    assert used_line_for(conn)(t.id) is None
    use(conn, t.id, name="ppt-maker")
    use(conn, t.id, name="chart-style", tool="SkillRead")
    use(conn, t.id, name="ppt-maker", tool="SkillRead")
    assert used_line_for(conn)(t.id) == {
        "text_key": "skill.export_footer_used",
        "params": {"names": "ppt-maker、chart-style"},
    }
