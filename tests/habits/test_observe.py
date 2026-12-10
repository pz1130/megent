# tests/habits/test_observe.py
import pytest
from megent.habits.observe import HabitObserver
from megent.habits.profile import TaskProfiler
from megent.history.store import EntryKind as K
from megent.mail.learn import DraftsOut
from megent.tasks.store import TaskState as S
from megent.drawers import Drawer
from tests.fakes import FakeBg

PROFILE = {"task_type": "email", "recipient": "Wang@B.com", "purpose": "reply", "language": "zh"}

@pytest.fixture
def env(conn, history, tasks, settings, redactor):
    bg = FakeBg([])
    prof = TaskProfiler(conn, history, bg)
    obs = HabitObserver(conn, history, prof, bg, settings)
    t = tasks.create(history.new_session("pending"), "回审计邮件", "client", drawer=Drawer.WORK, prompt_version="stage2-1")
    history.append(t.session_id, K.USER_MESSAGE, {"text": "帮我回王总的审计意见"}, role="user", channel="client")
    return bg, prof, obs, t, DraftsOut(conn, redactor), conn

async def test_profile_once_and_recipient_normalized(env):
    bg, prof, obs, t, drafts, conn = env
    bg.outputs = [PROFILE]
    p = await prof.ensure(t)
    assert p["recipient"] == "wang@b.com" and p["task_type"] == "email"
    assert await prof.ensure(t) == p and len(bg.calls) == 1


async def test_moved_task_reprofiles_using_the_new_drawer_categories(env, history, tasks):
    from megent.drawers import change_task_drawer
    from megent.tasks.store import Origin

    bg, profiler, _, task, _, conn = env
    conn.execute("INSERT INTO recipient_categories VALUES ('work','wang@b.com','审计','x')")
    conn.execute("INSERT INTO recipient_categories VALUES ('personal','wang@b.com','客户','x')")
    child = tasks.create(history.new_session("pending"), "回审计邮件·接着", "client", drawer=Drawer.WORK,
                         prompt_version="stage2-1", origin=Origin.FOLLOWUP, follows_task=task.id)
    bg.outputs = [PROFILE, PROFILE]
    assert (await profiler.ensure(child))["recipient_category"] == "审计"
    assert change_task_drawer(conn, task.id, Drawer.PERSONAL, "client")
    assert (await profiler.ensure(task))["recipient_category"] == "客户"
    assert await profiler.ensure(child) is None

async def test_mail_diff_becomes_observations_with_copied_context(env):
    bg, prof, obs, t, drafts, conn = env
    bg.outputs = [PROFILE]; await prof.ensure(t)
    d = drafts.mail(t.id, "work", "qq", "d@q", None, ["wang@b.com"], "Re: 审计", "We agree with your comments.")
    drafts.close(d, "compared", final_ref="5", final_body="Noted. We will revise by Friday.")
    bg.outputs = [{"observations": [{"aspect": "wording", "observed": "不写 We agree", "supports_habit": "m_nope"}]}]
    assert await obs.run_once() == 1
    row = conn.execute("SELECT task_type, recipient, purpose, language, aspect, observed, source, supports_habit"
                       " FROM habit_observations").fetchone()
    assert tuple(row) == ("email", "wang@b.com", "reply", "zh", "wording", "不写 We agree", "mail_diff", None)
    assert conn.execute("SELECT body, final_body, observed FROM drafts_out WHERE id=?", (d,)).fetchone() == ("", None, 1)

async def test_unchanged_without_applied_habit_records_nothing(env):
    bg, prof, obs, t, drafts, conn = env
    bg.outputs = [PROFILE]; await prof.ensure(t)
    d = drafts.mail(t.id, "work", "qq", "d2@q", None, ["wang@b.com"], "x", "y")
    drafts.close(d, "unchanged", final_ref="6")
    await obs.run_once()
    assert conn.execute("SELECT count(*) FROM habit_observations").fetchone()[0] == 0
    assert len(bg.calls) == 1                                   # 只有画像那一次

async def test_unchanged_with_applied_habit_is_support_only(env):
    bg, prof, obs, t, drafts, conn = env
    bg.outputs = [PROFILE]; await prof.ensure(t)
    conn.execute("INSERT INTO habits (record_id, drawer, task_type, aspect, evidence, created_at) VALUES ('m_h1','work','email','length',3,'x')")
    conn.execute("INSERT INTO memory_records (id, version, type, content, drawer, block, status, created_at, updated_at)"
                 " VALUES ('m_h1', 1, 'habit', '给审计的回复不超过一页', 'work', 'speaking', 'active', 'x', 'x')")
    conn.execute("INSERT INTO context_ledger VALUES (?, 'habit', 'm_h1', 'x')", (t.id,))
    d = drafts.mail(t.id, "work", "qq", "d3@q", None, ["wang@b.com"], "x", "y")
    drafts.close(d, "unchanged", final_ref="7")
    await obs.run_once()
    assert conn.execute("SELECT support_only, supports_habit, source FROM habit_observations").fetchone() == (1, "m_h1", "unchanged")

async def test_feedback_after_delivery_is_observed(env, tasks, history):
    bg, prof, obs, t, drafts, conn = env
    bg.outputs = [PROFILE]; await prof.ensure(t)
    history.append(t.session_id, K.MODEL_TEXT, {"text": "初版"}, role="assistant")
    history.append(t.session_id, K.USER_MESSAGE, {"text": "太长了，别这么客气"}, role="user", channel="feishu")
    tasks.transition(t.id, S.RUNNING, "s"); tasks.transition(t.id, S.DONE, "x")
    bg.outputs = [{"observations": [{"aspect": "length", "observed": "要短"}, {"aspect": "tone", "observed": "不客套"}]}]
    assert await obs.run_once() == 2
    assert {r[0] for r in conn.execute("SELECT source FROM habit_observations")} == {"feedback"}

async def test_feedback_after_delivery_that_opens_followup_is_observed_once(env, tasks, history):
    """A 交付 → 你说"太客气了，改直接一点" → 它成了接着做的 B 的第一句 → B 做完：这句话记成对 A 的反馈，只记一次。"""
    from megent.tasks.store import Origin
    bg, prof, obs, a, drafts, conn = env
    bg.outputs = [PROFILE]; await prof.ensure(a)
    tasks.transition(a.id, S.RUNNING, "s"); tasks.transition(a.id, S.DONE, "x")
    b = tasks.create(history.new_session("pending"), "回审计邮件·接着", "client", drawer=Drawer.WORK,
                     prompt_version="stage2-1", origin=Origin.FOLLOWUP, follows_task=a.id)
    e = history.append(b.session_id, K.USER_MESSAGE, {"text": "太客气了，改直接一点"}, role="user", channel="feishu")
    history.append(b.session_id, K.SYSTEM_NOTE, {"text": "（系统说明）这是接着任务【回审计邮件】做的。"}, role="system")
    pb, pa = await prof.ensure(b), await prof.ensure(a)
    assert (pb["task_type"], pb["recipient"]) == (pa["task_type"], pa["recipient"]) and len(bg.calls) == 1   # B 照抄 A 的画像，不调模型
    tasks.transition(b.id, S.RUNNING, "s"); tasks.transition(b.id, S.DONE, "x")
    bg.outputs = [{"observations": [{"aspect": "tone", "observed": "不客套，直接说"}]}]
    total = 0
    for _ in range(6):
        total += await obs.run_once()
    assert total == 1 and len(bg.calls) == 2                                  # 只调了一次观察
    assert "太客气了，改直接一点" in bg.calls[-1]["user"]
    row = conn.execute("SELECT task_id, task_type, recipient, source, source_ref, occasion FROM habit_observations").fetchone()
    assert row == (a.id, "email", "wang@b.com", "feedback", str(e), a.id)

async def test_followup_profiles_the_original_task_never_its_own_feedback(env, tasks, history):
    """A 做的时候后台模型不通、没有画像；接着做的 B 第一句是"太客气了"。B 的画像要按 A 的那句活来做，
    做不成就先不写（第 24 轮审阅）。"""
    from megent.models.gateway import ModelUnavailable
    from megent.tasks.store import Origin
    bg, prof, obs, a, drafts, conn = env
    b = tasks.create(history.new_session("pending"), "回审计邮件·接着", "client", drawer=Drawer.WORK,
                     prompt_version="stage2-1", origin=Origin.FOLLOWUP, follows_task=a.id)
    history.append(b.session_id, K.USER_MESSAGE, {"text": "太客气了，改直接一点"}, role="user", channel="feishu")
    bg.outputs = [ModelUnavailable(cause="http_5xx", text_key="health.model_failing", params={})]
    assert await prof.ensure(b) is None
    assert conn.execute("SELECT count(*) FROM task_profiles").fetchone()[0] == 0         # 没拿自己的话凑一个
    bg.outputs = [PROFILE]
    pb = await prof.ensure(b)
    assert "帮我回王总的审计意见" in bg.calls[-1]["user"] and "太客气了" not in bg.calls[-1]["user"]
    assert pb["recipient"] == "wang@b.com" and prof.get(a.id)["recipient"] == "wang@b.com"
    c = tasks.create(history.new_session("pending"), "回审计邮件·再改", "client", drawer=Drawer.WORK,
                     prompt_version="stage2-1", origin=Origin.FOLLOWUP, follows_task=b.id)
    history.append(c.session_id, K.USER_MESSAGE, {"text": "第二段删掉"}, role="user", channel="feishu")
    calls = len(bg.calls)
    assert (await prof.ensure(c))["recipient"] == "wang@b.com" and len(bg.calls) == calls   # 再往下接着做的也照抄

async def test_forgetting_source_drops_observations_and_profile(env, history):
    from megent.habits.observe import drop_for_entries
    bg, prof, obs, t, drafts, conn = env
    bg.outputs = [PROFILE]; await prof.ensure(t)
    e = history.append(t.session_id, K.USER_MESSAGE, {"text": "太长了"}, role="user", channel="feishu")
    conn.execute("INSERT INTO habit_observations (drawer, task_id, task_type, aspect, observed, source, source_ref,"
                 " template_version, created_at) VALUES ('work', ?, 'email', 'length', '要短', 'feedback', ?, 'v', 'x')",
                 (t.id, str(e)))
    assert drop_for_entries(conn, [e]) == 1
    assert conn.execute("SELECT count(*) FROM task_profiles WHERE task_id=?", (t.id,)).fetchone()[0] == 0
    assert drop_for_entries(conn, [e]) == 0                          # 重复调没事

async def test_learning_paused_records_nothing(env, settings):
    bg, prof, obs, t, drafts, conn = env
    settings.set("habits.learning", {"paused": True, "off_types": []})
    d = drafts.mail(t.id, "work", "qq", "d4@q", None, ["a@b"], "x", "y")
    drafts.close(d, "compared", final_ref="8", final_body="z")
    await obs.run_once()
    assert conn.execute("SELECT count(*) FROM habit_observations").fetchone()[0] == 0
    assert conn.execute("SELECT observed FROM drafts_out WHERE id=?", (d,)).fetchone()[0] == 1

async def test_clear_while_observing_cannot_restore_an_old_draft(env):
    from megent.habits.observe import invalidate_pending_observations

    bg, prof, obs, task, drafts, conn = env
    bg.outputs = [PROFILE]
    await prof.ensure(task)
    draft = drafts.mail(task.id, "work", "qq", "old@q", None, ["wang@b.com"], "x", "original")
    drafts.close(draft, "compared", final_ref="9", final_body="revised")

    class ClearingBg(FakeBg):
        async def complete_json(self, *args, **kwargs):
            invalidate_pending_observations(conn)
            return await super().complete_json(*args, **kwargs)

    obs.bg = ClearingBg([{"observations": [{"aspect": "tone", "observed": "写得直接"}]}])
    assert await obs.run_once() == 0
    assert conn.execute("SELECT body, final_body, observed FROM drafts_out WHERE id=?", (draft,)).fetchone() == (
        "", None, 1)
    assert not conn.execute("SELECT id FROM habit_observations").fetchone()


async def test_clear_ignores_old_feedback_but_keeps_new_feedback(env, history, tasks):
    from megent.habits.observe import invalidate_pending_observations

    bg, prof, obs, task, _, conn = env
    bg.outputs = [PROFILE]
    await prof.ensure(task)
    history.append(task.session_id, K.MODEL_TEXT, {"text": "初稿"}, role="assistant")
    history.append(task.session_id, K.USER_MESSAGE, {"text": "清空前的反馈"}, role="user", channel="client")
    invalidate_pending_observations(conn)
    ref = history.append(task.session_id, K.USER_MESSAGE, {"text": "清空后的反馈"}, role="user", channel="client")
    tasks.transition(task.id, S.RUNNING, "s")
    tasks.transition(task.id, S.DONE, "x")
    bg.outputs = [{"observations": [{"aspect": "tone", "observed": "写得直接"}]}]
    assert await obs.run_once() == 1
    assert "清空前的反馈" not in bg.calls[-1]["user"]
    assert conn.execute("SELECT source_ref FROM habit_observations").fetchone() == (str(ref),)
