import pytest
from megent.eval.rollout import Rollouts
from megent.harness.budget import Budget
from megent.outbox import render_text
from megent.prompts import CURRENT_TASK_PROMPT

class FakeExam:
    """记录跑了哪些；按标签给出预先定好的成绩。"""
    def __init__(self, settings, results):
        self.settings, self.results, self.runs = settings, results, []
        self.finished = {}
    def label(self, prompt_version=None, work=None, background=None):
        return f"{prompt_version or self.settings.get('prompts.task_version')}|x|w|b"
    async def run(self, label=None, purpose=None, **kw):
        self.runs.append((label, purpose, kw)); self.finished.setdefault(label, []).append(f"r{len(self.runs)}")
        return self.finished[label][-1]
    def _finished(self, label): return self.finished.get(label, [])
    def compare(self, current, new): return self.results.get(new, [])
    async def comparisons(self, cur, new, n=3):
        return [{"reference": f"原文{i}", "current": f"现在{i}", "new": f"新的{i}"} for i in range(n)]
    def items_count(self): return 25

@pytest.fixture
def make(conn, settings, cards_n):
    cards, notifier, said = cards_n
    def _f(results):
        settings.set("prompts.task_version", "stage1-1")
        ex = FakeExam(settings, results)
        return Rollouts(conn, settings, ex, Budget(conn, settings), cards, notifier), ex, said
    return _f

async def test_stage2_prompt_auto_scored_against_stage1_baseline_and_applied(make, settings):
    ro, ex, said = make({})
    ex.finished["stage1-1|x|w|b"] = ["b1", "b2"]                  # 阶段 1 的两遍基线
    assert await ro.check_prompt() == "applied"
    assert settings.get("prompts.task_version") == CURRENT_TASK_PROMPT
    assert [r[1] for r in ex.runs] == ["rollout_candidate"]         # 当前版本有两遍，不补跑；新版本跑一遍
    assert ex.runs[0][2]["prompt_version"] == CURRENT_TASK_PROMPT
    assert render_text(ro.upgraded_line("t1")).startswith(f"派活的系统提示换成了新版本 {CURRENT_TASK_PROMPT}")
    assert ro.upgraded_line("t2") is None
    assert await ro.check_prompt() is None                          # 只评一次

async def test_interrupted_candidate_run_resumes_and_upgrades(make, settings, conn):
    from megent.models.gateway import ModelUnavailable
    ro, ex, said = make({})
    ex.finished["stage1-1|x|w|b"] = ["b1", "b2"]
    real_run = ex.run
    async def flaky(label=None, purpose=None, **kw):
        ex.run = real_run
        raise ModelUnavailable(cause="http_5xx", text_key="health.model_failing", params={})
    ex.run = flaky
    with pytest.raises(ModelUnavailable):                           # 让 Recovery 知道这次没成
        await ro.check_prompt()
    assert conn.execute("SELECT status FROM rollouts WHERE kind='prompt'").fetchone()[0] == "running"
    assert settings.get("prompts.task_version") == "stage1-1"
    assert await ro.check_prompt() == "applied"                     # 稍后重试：接着做完，不是跳过
    assert settings.get("prompts.task_version") == CURRENT_TASK_PROMPT
    assert conn.execute("SELECT count(*) FROM rollouts WHERE kind='prompt'").fetchone()[0] == 1

async def test_finished_candidate_run_not_repeated_on_resume(make, conn):
    ro, ex, said = make({})
    ex.finished["stage1-1|x|w|b"] = ["b1", "b2"]
    ex.finished[f"{CURRENT_TASK_PROMPT}|x|w|b"] = ["c1"]                          # 候选那一遍上次已经跑完，比较前崩了
    conn.execute("INSERT INTO rollouts (kind, current, candidate, status, created_at) "
                 "VALUES ('prompt', 'stage1-1', ?, 'running', 'x')", (CURRENT_TASK_PROMPT,))
    assert await ro.check_prompt() == "applied" and ex.runs == []

async def test_worse_prompt_waits_for_upgrade(make, settings):
    ro, ex, said = make({f"{CURRENT_TASK_PROMPT}|x|w|b": [("score", 0.82, 0.61), ("known_correct", 0.9, 0.7)]})
    ex.finished["stage1-1|x|w|b"] = ["b1"]                          # 只有一遍：补跑一遍
    assert await ro.check_prompt() == "waiting_you"
    assert [r[1] for r in ex.runs] == ["rollout_current", "rollout_candidate"]
    assert settings.get("prompts.task_version") == "stage1-1"       # 没说"升"之前一直用原来的
    text = said[-1]
    assert "score：0.82 → 0.61" in text and "你的原文：原文0" in text and "新的：新的2" in text
    assert await ro.decide(True) is True and settings.get("prompts.task_version") == CURRENT_TASK_PROMPT

async def test_keep_stays_on_current(make, settings):
    ro, ex, said = make({f"{CURRENT_TASK_PROMPT}|x|w|b": [("score", 0.82, 0.61)]})
    ex.finished["stage1-1|x|w|b"] = ["b1", "b2"]
    await ro.check_prompt()
    assert await ro.decide(False) is True and settings.get("prompts.task_version") == "stage1-1"
    assert await ro.decide(True) is False                            # 已经定了

async def test_exam_runs_without_asking_about_cost(make, settings, cards_n):
    """费用不设上限：考试不再先问"要花多少、跑不跑"，直接跑"""
    settings.set("budget.monthly", {"amount": 1, "currency": "CNY"})
    ro, ex, said = make({})
    ex.finished["stage1-1|x|w|b"] = ["b1", "b2"]
    await ro.check_prompt()
    assert [r[1] for r in ex.runs] == ["rollout_candidate"]
    assert not [c for c in cards_n[0].open_cards() if c.kind == "exam_estimate_rollout"]


async def test_leftover_estimating_rollout_just_runs(make, settings, conn, cards_n):
    settings.set("budget.monthly", {"amount": 1, "currency": "CNY"})
    ro, ex, _ = make({})
    conn.execute("INSERT INTO rollouts (kind, current, candidate, status, created_at) "
                 "VALUES ('prompt', 'stage1-1', ?, 'estimating', 'x')", (CURRENT_TASK_PROMPT,))
    await ro.check_prompt()
    assert ex.runs
    assert not cards_n[0].open_cards()


async def test_decision_is_tied_to_the_waiting_rollout(make, settings, conn):
    ro, ex, _ = make({f"{CURRENT_TASK_PROMPT}|x|w|b": [("score", 0.82, 0.61)]})
    ex.finished["stage1-1|x|w|b"] = ["b1", "b2"]
    await ro.check_prompt()
    original_id = ro.waiting_id()
    assert original_id is not None
    assert await ro.decide(False, rollout_id=original_id)
    next_id = conn.execute("INSERT INTO rollouts (kind, current, candidate, status, created_at) "
                           "VALUES ('prompt', 'stage1-1', ?, 'waiting_you', 'x')", (CURRENT_TASK_PROMPT,)).lastrowid

    assert not await ro.decide(True, rollout_id=original_id)
    assert settings.get("prompts.task_version") == "stage1-1"
    assert ro.waiting_id() == next_id
