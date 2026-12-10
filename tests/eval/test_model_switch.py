import pytest
from megent.eval.model_switch import ModelSwitch

OLD = {"provider": "anthropic", "model": "m1"}
NEW = {"provider": "openai", "model": "gpt-x"}

@pytest.fixture
def env(conn, settings, cards_n):
    from tests.eval.test_rollout import FakeExam
    from megent.eval.rollout import Rollouts
    from megent.harness.budget import Budget
    cards, n, said = cards_n
    settings.set("models.providers", [{"id": "anthropic", "kind": "anthropic", "context_size": 100000, "base_url": None},
                                      {"id": "openai", "kind": "openai", "context_size": 100000, "base_url": None}])
    settings.set("models.slots", {"work": OLD, "background": OLD, "screen": None})
    ex = FakeExam(settings, {})
    ex.blind = []
    async def ask_blind(run_id, n=3):
        ex.blind.append(run_id); return ["c1", "c2", "c3"]
    ex.ask_blind = ask_blind
    started = []
    class Lookup:
        def start(self, prev, new): started.append((prev, new))
    ro = Rollouts(conn, settings, ex, Budget(conn, settings), cards, n)
    return ModelSwitch(conn, settings, ex, ro, cards, n, lookup=Lookup()), ex, settings, said, started, ro

async def test_work_model_change_waits_for_blind_and_switch(env):
    ms, ex, settings, said, started, ro = env
    slots = await ms.intercept({"work": NEW, "background": OLD, "screen": None})
    assert slots["work"] == OLD and settings.get("models.pending_work") == NEW
    await ms.start()
    assert ex.blind and "请先猜一猜下面 3 组" in said[-1]
    assert settings.get("models.slots")["work"] == OLD               # 没说"换"之前不换，分数再好也不换
    assert await ms.decide(True)
    assert settings.get("models.slots")["work"] == NEW and settings.get("models.pending_work") is None
    assert started == [("anthropic/m1", "openai/gpt-x")]

async def test_two_starts_at_once_make_one_evaluation(env, conn):
    """保存设置后起的评测和启动恢复起的评测撞在一起：只跑一套、只发一套盲选卡。"""
    import asyncio
    ms, ex, settings, said, started, ro = env
    await ms.intercept({"work": NEW, "background": OLD, "screen": None})
    real = ex.run
    async def slow(*a, **k):
        await asyncio.sleep(0.01)
        return await real(*a, **k)
    ex.run = slow
    await asyncio.gather(ms.start(), ms.start())
    assert len(ex.blind) == 1
    assert conn.execute("SELECT count(*) FROM rollouts WHERE kind='work_model'").fetchone()[0] == 1
    assert sum("请先猜一猜下面 3 组" in x for x in said) == 1

async def test_dont_switch_keeps_old(env):
    ms, ex, settings, said, started, ro = env
    await ms.intercept({"work": NEW, "background": OLD, "screen": None})
    await ms.start()
    assert await ms.decide(False) and settings.get("models.slots")["work"] == OLD and started == []

async def test_second_change_supersedes_first_and_confirm_applies_only_evaluated(env, conn):
    ms, ex, settings, said, started, ro = env
    B = {"provider": "openai", "model": "gpt-y"}
    await ms.intercept({"work": NEW, "background": OLD, "screen": None})
    await ms.start()                                                  # A 考完，等你说"换"
    a_row = conn.execute("SELECT id FROM rollouts WHERE kind='work_model' AND status='waiting_you'").fetchone()[0]
    await ms.intercept({"work": B, "background": OLD, "screen": None})      # 等确认期间又选了 B（B 还没考）
    assert conn.execute("SELECT status FROM rollouts WHERE id=?", (a_row,)).fetchone()[0] == "superseded"
    assert "gpt-x" in said[-1] and "gpt-y" in said[-1]                # 告诉你 A 的评测作废、改评 B
    assert await ms.decide(True) is False                             # 没有等你确认的评测，"换"不起作用
    assert settings.get("models.slots")["work"] == OLD and started == []
    await ms.start()                                                  # B 考完
    assert await ms.decide(True)
    assert settings.get("models.slots")["work"] == B and started == [("anthropic/m1", "openai/gpt-y")]

async def test_decide_uses_rollout_candidate_not_pending(env, conn):
    ms, ex, settings, said, started, ro = env
    await ms.intercept({"work": NEW, "background": OLD, "screen": None})
    await ms.start()
    settings.set("models.pending_work", {"provider": "openai", "model": "gpt-z"})   # 绕过 intercept 被改了
    assert await ms.decide(True)
    assert settings.get("models.slots")["work"] == NEW
    assert settings.get("models.pending_work") == {"provider": "openai", "model": "gpt-z"}   # 不一样就不清

class FakeBench:
    def __init__(self, verdict):
        self.verdict, self.calls = verdict, []
    def estimate_calls(self): return 30
    async def run(self, current, candidate):
        from megent.eval.bg_bench import BenchResult
        self.calls.append((current, candidate))
        return BenchResult(self.verdict, 10, 10, 10 if self.verdict != "worse" else 7, 2, 6, 2,
                           ["格式合格：10/10 → 7/10"] if self.verdict == "worse" else [])

async def test_background_not_worse_switches_automatically(env):
    ms, ex, settings, said, started, ro = env
    ms._bench = FakeBench("ok")
    await ms.intercept({"work": OLD, "background": NEW, "screen": None})
    await ms.start()
    assert settings.get("models.slots")["background"] == NEW and ex.blind == []
    assert ex.runs == [] and ms._bench.calls == [(OLD, NEW)]           # 不跑考题，跑后台的活

async def test_background_worse_waits_for_upgrade(env):
    ms, ex, settings, said, started, ro = env
    ms._bench = FakeBench("worse")
    await ms.intercept({"work": OLD, "background": NEW, "screen": None})
    await ms.start()
    assert settings.get("models.slots")["background"] == OLD and "后台模型" in said[-1] and "7/10" in said[-1]
    assert await ro.decide(True) and settings.get("models.slots")["background"] == NEW

async def test_background_too_few_samples_never_switches_by_itself(env):
    ms, ex, settings, said, started, ro = env
    ms._bench = FakeBench("too_few")
    await ms.intercept({"work": OLD, "background": NEW, "screen": None})
    await ms.start()
    assert settings.get("models.slots")["background"] == OLD and "样本" in said[-1]


@pytest.mark.parametrize("outcome", ["work_switched", "work_kept", "background_auto", "background_approved"])
async def test_client_receives_committed_settings_when_model_evaluation_ends(env, monkeypatch, outcome):
    ms, _, settings, _, _, ro = env
    slot = "background" if outcome.startswith("background") else "work"
    pending = f"models.pending_{slot}"
    snapshots = []

    async def push(method, _params):
        if method == "settings.changed":
            assert not ms.conn.in_transaction
            snapshots.append((settings.get("models.slots")[slot], settings.get(pending)))

    monkeypatch.setattr(ms.cards, "push", push)
    if slot == "background":
        ms._bench = FakeBench("ok" if outcome == "background_auto" else "worse")
    await ms.save_slots({**settings.get("models.slots"), slot: NEW})
    assert snapshots == [(OLD, NEW)]
    await ms.start()
    if slot == "work":
        assert await ms.decide(outcome == "work_switched")
    elif outcome == "background_approved":
        assert await ro.decide(True)

    expected = OLD if outcome == "work_kept" else NEW
    assert snapshots == [(OLD, NEW), (expected, None)]


async def test_model_switch_exam_does_not_ask_about_cost(env):
    """费用不设上限：换模型的考试不再先问要花多少、跑不跑"""
    ms, ex, settings, said, started, ro = env
    settings.set("budget.monthly", {"amount": 1, "currency": "CNY"})
    await ms.intercept({"work": NEW, "background": OLD, "screen": None})
    assert await ms.start() != ["estimating"]
    assert not [c for c in ms.cards.open_cards() if c.kind.startswith("exam_estimate")]


async def test_model_decision_is_bound_to_its_original_rollout(env):
    ms, ex, settings, said, started, ro = env
    await ms.intercept({"work": NEW, "background": OLD, "screen": None})
    await ms.start()
    original = ms.waiting_id()
    next_model = {"provider": "openai", "model": "next"}
    await ms.intercept({"work": next_model, "background": OLD, "screen": None})
    await ms.start()
    assert original != ms.waiting_id()
    assert not await ms.decide(True, rollout_id=original)
    assert settings.get("models.slots")["work"] == OLD
    assert await ms.decide(True, rollout_id=ms.waiting_id())
    assert settings.get("models.slots")["work"] == next_model


async def test_work_selection_seeds_unconfigured_slot_without_exam(env):
    ms, ex, settings, said, started, ro = env
    settings.set("models.slots", {"work": None, "background": None, "screen": None})
    requested = {"work": NEW, "background": OLD, "screen": None}
    assert await ms.intercept(requested) == requested
    assert settings.get("models.pending_work") is None and settings.get("models.pending_background") is None
    assert await ms.start() == [] and ex.runs == []


async def test_client_slot_save_commits_pending_and_active_together(env, monkeypatch):
    import sqlite3
    from megent.control.client_api import ClientApi

    ms, ex, settings, said, started, ro = env
    api = ClientApi(ms.conn, settings, None, ms.cards, ms.notifier, None, None, None, None, None, None,
                    model_switch=ms)
    set_value = settings.set

    def reject_slots(key, value):
        if key == "models.slots":
            raise sqlite3.OperationalError("disk full")
        return set_value(key, value)

    monkeypatch.setattr(settings, "set", reject_slots)
    with pytest.raises(sqlite3.OperationalError):
        await api.call("settings.set", {"key": "models.slots", "value": {
            "work": NEW, "background": OLD, "screen": NEW}})
    assert settings.get("models.pending_work") is None
    assert settings.get("models.slots")["screen"] is None
    monkeypatch.setattr(settings, "set", set_value)
    await api.call("settings.set", {"key": "models.slots", "value": {
        "work": NEW, "background": OLD, "screen": NEW}})
    assert settings.get("models.pending_work") == NEW
    assert settings.get("models.slots") == {"work": OLD, "background": OLD, "screen": NEW}
    await ms.start()


async def test_superseded_background_benchmark_cannot_retry_the_old_request(env, redactor):
    import asyncio
    from megent.eval.bg_bench import BgBench
    from megent.models.background import BackgroundModel
    from tests.eval.test_bg_bench import seed
    from tests.fakes import FakeKeychain, UsageModel, http_error

    ms, ex, settings, said, started, ro = env
    conn = ms.conn
    seed(conn, 4)
    seed(conn, 4, "route-2")
    retrying, proceed = asyncio.Event(), asyncio.Event()

    async def sleep(_):
        retrying.set()
        await proceed.wait()

    model = UsageModel([("error", http_error(503))])
    bg = BackgroundModel(conn, settings, FakeKeychain({"model:anthropic": "k" * 20}), redactor,
                         model_factory=lambda *a, **k: model, sleep=sleep)
    ms._bench = BgBench(conn, bg)
    await ms.intercept({"work": OLD, "background": NEW, "screen": None})
    running = asyncio.create_task(ms.start())
    await asyncio.wait_for(retrying.wait(), 1)
    next_model = {**NEW, "model": "gpt-y"}
    await ms.intercept({"work": OLD, "background": next_model, "screen": None})
    proceed.set()
    await asyncio.wait_for(running, 1)
    assert len(model.calls) == 1
    assert conn.execute("SELECT status FROM rollouts WHERE kind='background_model'").fetchone() == ("superseded",)
    assert settings.get("models.slots")["background"] == OLD
    assert settings.get("models.pending_background") == next_model


async def test_work_switch_applies_directly_when_there_are_no_exam_items(env):
    """题库是空的（还没导入资料）：换干活模型直接生效，不会永远停在"候选"。"""
    ms, ex, settings, said, started, ro = env
    ex.items_count = lambda: 0
    changed = []
    ms._on_work_changed = lambda: changed.append(True)
    await ms.intercept({"work": NEW, "background": OLD, "screen": None})
    assert settings.get("models.slots")["work"] == OLD          # 先当候选
    assert await ms.start() == ["applied"]
    assert settings.get("models.slots")["work"] == NEW and settings.get("models.pending_work") is None
    assert started == [("anthropic/m1", "openai/gpt-x")] and changed == [True] and ex.runs == []
    assert "gpt-x" in said[-1]
