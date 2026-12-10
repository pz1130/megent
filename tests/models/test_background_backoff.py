# tests/models/test_background_backoff.py
"""同一件后台活连续出错：一轮比一轮等得久，满 5 轮停下、每天只再试一轮，首页提示；成功一次就清零。
（2026-12-10：一条任务摘要 6 天里重试了 8440 次，把模型套餐的额度用光。）"""
import asyncio

import pytest
from agentscope.message import TextBlock

from megent.harness.limits import BG_BACKOFF_S, BG_GIVE_UP_ROUNDS, BG_GIVE_UP_WAIT_S
from megent.models.background import (CALLS_PER_ROUND, BackgroundModel, BgBackoff, bg_health_problems,
                                      failure_streak)
from megent.models.gateway import ModelFatal, ModelUnavailable
from tests.fakes import FakeKeychain, UsageModel, http_error


@pytest.fixture
def make(conn, settings, redactor):
    settings.set("models.providers", [{"id": "anthropic", "kind": "anthropic", "context_size": 200000}])
    settings.set("models.slots", {"work": {"provider": "anthropic", "model": "w"},
                                  "background": None, "screen": None})

    def build(script):
        model = UsageModel(script, (10, 5))
        bg = BackgroundModel(conn, settings, FakeKeychain({"model:anthropic": "sk-ant-api03-" + "k" * 40}),
                             redactor, model_factory=lambda cfg, name, key, **kw: model,
                             sleep=lambda s: asyncio.sleep(0))
        return bg, model
    return build


def _age(conn, seconds):
    """把已经记下的调用都挪到 seconds 秒以前（等于时间过去了）。"""
    conn.execute("UPDATE model_calls SET at = strftime('%Y-%m-%dT%H:%M:%fZ', at, ?)", (f"-{seconds} seconds",))


def _round_of_500s():
    return [("error", http_error(500))] * CALLS_PER_ROUND


async def test_failed_round_waits_before_the_same_job_calls_again(make, conn):
    build = make
    bg, model = build(_round_of_500s() + [("ok", [TextBlock(text="好了")])])
    with pytest.raises(ModelUnavailable) as first:
        await bg.complete("task_summary:t_1", "s-1", "s", "u")
    assert not isinstance(first.value, BgBackoff)
    calls = len(model.calls)
    with pytest.raises(BgBackoff) as held:
        await bg.complete("task_summary:t_1", "s-1", "s", "u")
    assert len(model.calls) == calls                          # 没再打到模型服务
    assert BG_BACKOFF_S[0] - 5 < held.value.wait_s <= BG_BACKOFF_S[0] and held.value.rounds == 1
    assert (await bg.complete("extract:t_2", "e-1", "s", "u")).text == "好了"   # 别的活不受影响
    _age(conn, BG_BACKOFF_S[0] + 1)
    bg2, model2 = build([("ok", [TextBlock(text="ok")])])
    assert (await bg2.complete("task_summary:t_1", "s-1", "s", "u")).text == "ok"
    assert failure_streak(conn, "task_summary:t_1")[0] == 0   # 成功一次就清零


async def test_waits_grow_then_gives_up_and_shows_on_home(make, conn):
    build = make
    job = "task_summary:t_bad"
    waits = []
    for r in range(BG_GIVE_UP_ROUNDS):
        bg, _ = build(_round_of_500s())
        with pytest.raises(ModelUnavailable):
            await bg.complete(job, "s-1", "s", "u")
        with pytest.raises(BgBackoff) as held:
            await bg.complete(job, "s-1", "s", "u")
        waits.append(held.value.wait_s)
        if r < BG_GIVE_UP_ROUNDS - 1:
            assert bg_health_problems(conn) == []
        _age(conn, held.value.wait_s + 1)
    assert waits == sorted(waits) and waits[-1] > BG_GIVE_UP_WAIT_S - 60
    assert [round(w / 60) for w in waits[:4]] == [round(b / 60) for b in BG_BACKOFF_S]
    assert sum(1 for _ in conn.execute("SELECT 1 FROM model_calls WHERE job=?", (job,))) \
        == BG_GIVE_UP_ROUNDS * CALLS_PER_ROUND
    conn.execute("INSERT INTO model_calls (job, template_version, slot, ok, cause, at) "
                 "SELECT 'task:t_x', 'w', 'work', 0, 'http_500', at FROM model_calls WHERE job=?", (job,))
    problems = bg_health_problems(conn)          # 干活的调用（task:…）不算后台活
    assert [p["text_key"] for p in problems] == ["health.bg_gave_up"]
    assert problems[0]["params"]["count"] == 1 and problems[0]["params"]["what"] == "任务结束摘要"


async def test_fatal_answer_counts_too_but_user_probe_is_never_held(make):
    build = make
    bg, model = build([("error", http_error(401))] * 3)
    with pytest.raises(ModelFatal):
        await bg.complete("tidy:2", "t-1", "s", "u")
    with pytest.raises(BgBackoff):
        await bg.complete("tidy:2", "t-1", "s", "u")
    for _ in range(2):
        with pytest.raises(ModelFatal):
            await bg.complete("probe", "p-1", "s", "u")       # 你点的"测一下模型"：每次都真去试
    assert len(model.calls) == 3


async def test_summary_queue_moves_past_a_held_task(conn, tasks, history):
    """一条摘要还在等，后面任务的摘要照写。"""
    from megent.harness.summary import TaskSummaries
    from tests.harness.test_summary import finished

    ids = [finished(tasks, history, title)[0].id for title in ("老是失败的", "正常的")]

    class Bg:
        async def complete_json(self, job, version, system, user, schema):
            if job.endswith(ids[0]):
                raise BgBackoff(job, 600.0, 2)
            return {"done": "做完了", "stopped_at": "", "open_points": "", "source_entry_ids": []}, None

    s = TaskSummaries(conn, tasks, history, Bg())
    assert await s.run_once() == 0
    assert await s.run_once() == 1
    assert [r[0] for r in conn.execute("SELECT task_id FROM task_summaries")] == [ids[1]]
