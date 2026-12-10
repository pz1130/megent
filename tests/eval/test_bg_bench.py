import json
import random
import pytest
from megent.eval.bg_bench import BgBench
from megent.models.catalog import Slot

CUR = {"provider": "anthropic", "model": "m1"}
NEW = {"provider": "openai", "model": "cheap"}
SCHEMA = {"type": "object", "required": ["facts"], "properties": {"facts": {"type": "array"}}}

class TwoModels:
    # 像 BackgroundModel：按 model_override 给出各自的输出；评判（slot=WORK）由 judge 决定
    def __init__(self, cur_out, new_out, judge):
        self.cur_out, self.new_out, self.judge, self.calls = cur_out, new_out, judge, []
    async def complete_json(self, job, template_version, system, user, schema, slot=Slot.BACKGROUND, model_override=None):
        self.calls.append((job, template_version, slot, model_override))
        if slot == Slot.WORK:
            a, b = json.loads(user.split("【结果 A】")[1].split("【结果 B】")[0]), json.loads(user.split("【结果 B】")[1])
            return self.judge(a, b), None
        out = self.cur_out if model_override == CUR else self.new_out
        if isinstance(out, Exception):
            raise out
        return out, None

def seed(conn, n, template="extract-2"):
    for i in range(n):
        conn.execute("INSERT INTO bg_samples (template_version, system, user, schema, at) VALUES (?, ?, ?, ?, ?)",
                     (template, "从对话里提取事实", f"对话 {i}：Alex 说周五前交审计回复，收件人王总", json.dumps(SCHEMA), f"2026-11-1{i % 10}"))

def prefer_more_facts(a, b):
    la, lb = len(a["facts"]), len(b["facts"])
    return {"better": "A" if la > lb else "B" if lb > la else "same", "why": "x"}

async def test_lenient_but_weaker_candidate_is_worse(conn):
    seed(conn, 4)
    seed(conn, 4, "route-2")
    bg = TwoModels({"facts": ["周五前交", "收件人王总"]}, {"facts": ["周五前交"]}, prefer_more_facts)
    r = await BgBench(conn, bg, rng=random.Random(1)).run(CUR, NEW)
    assert r.verdict == "worse" and (r.wins, r.losses) == (0, 8)
    judges = [c for c in bg.calls if c[2] == Slot.WORK]
    assert len(judges) == 8 and all(c[3] is None for c in judges)       # 评判用干活位置，不用新旧后台模型

async def test_equal_candidate_ok_and_invalid_json_counts(conn):
    from megent.models.background import BadModelOutput
    seed(conn, 4)
    seed(conn, 4, "route-2")
    same = {"facts": ["周五前交", "收件人王总"]}
    r = await BgBench(conn, TwoModels(same, same, prefer_more_facts), rng=random.Random(2)).run(CUR, NEW)
    assert r.verdict == "ok" and r.ties == 8
    r = await BgBench(conn, TwoModels(same, BadModelOutput("not json"), prefer_more_facts)).run(CUR, NEW)
    assert r.verdict == "worse" and (r.valid_current, r.valid_candidate) == (8, 0)

async def test_too_few_samples_calls_nothing(conn):
    seed(conn, 3)
    bg = TwoModels({}, {}, prefer_more_facts)
    r = await BgBench(conn, bg).run(CUR, NEW)
    assert r.verdict == "too_few" and bg.calls == []

def forget_once(conn, any_drops):
    """照 Forgetter._apply 的顺序模拟一次忘掉：forget_epoch 加一（阶段 1 做的），再调 any_drops。"""
    conn.execute("UPDATE forget_epoch SET n = n + 1 WHERE id=1")
    for f in any_drops: f()

def test_any_drops_clears_samples_without_touching_epoch(conn):
    from megent.eval.bg_bench import forget_epoch
    from megent.memory.forget_stage2 import stage2_drops
    seed(conn, 3)
    _, any_drops, _ = stage2_drops(conn, None)
    before = forget_epoch(conn)
    for f in any_drops: f()
    assert forget_epoch(conn) == before                               # 加一只由 Forgetter._apply 做，不重复加
    assert conn.execute("SELECT count(*) FROM bg_samples").fetchone()[0] == 0

async def test_forget_while_waiting_for_model_writes_no_sample(conn, settings, redactor):
    """先发起后台调用 → 等模型时忘掉了东西 → 模型才返回：旧输入不能写回 bg_samples。"""
    from megent.eval.bg_bench import forget_epoch
    from megent.memory.forget_stage2 import stage2_drops
    from megent.models.background import BackgroundModel
    from tests.fakes import FakeKeychain, UsageModel
    from agentscope.message import TextBlock
    _, any_drops, _ = stage2_drops(conn, None)
    class ForgetMidway(UsageModel):
        async def __call__(self, *a, **k):
            forget_once(conn, any_drops)                              # Forgetter 在这时提交了一次忘掉
            return await super().__call__(*a, **k)
    settings.set("models.providers", [{"id": "anthropic", "kind": "anthropic", "context_size": 100000, "base_url": None}])
    settings.set("models.slots", {"work": CUR, "background": CUR, "screen": None})
    model = ForgetMidway([("ok", [TextBlock(text='{"facts": ["周五前交"]}')])])
    bg = BackgroundModel(conn, settings, FakeKeychain({"model:anthropic": "k" * 20}), redactor,
                         model_factory=lambda *a, **k: model)
    before = forget_epoch(conn)
    await bg.complete_json("extract:t1", "extract-2", "从对话里提取事实", "我的银行卡号是 6222…", SCHEMA)
    assert forget_epoch(conn) == before + 1
    assert conn.execute("SELECT count(*) FROM bg_samples").fetchone()[0] == 0

async def test_bench_stops_when_samples_forgotten_midway(conn):
    from megent.eval.bg_bench import SamplesForgotten
    from megent.memory.forget_stage2 import stage2_drops
    seed(conn, 4)
    seed(conn, 4, "route-2")
    _, any_drops, _ = stage2_drops(conn, None)
    calls = {"n": 0}
    def judge(a, b):
        calls["n"] += 1
        if calls["n"] == 2:
            forget_once(conn, any_drops)                              # 评到第二条时忘掉了东西
        return prefer_more_facts(a, b)
    same = {"facts": ["周五前交"]}
    with pytest.raises(SamplesForgotten):
        await BgBench(conn, TwoModels(same, same, judge), rng=random.Random(3)).run(CUR, NEW)
    assert conn.execute("SELECT count(*) FROM bg_samples").fetchone()[0] == 0

def test_samples_capped_per_template(conn):
    seed(conn, 12, "extract-2"); seed(conn, 2, "route-2")
    s = BgBench(conn, None).samples()
    assert sum(x["template_version"] == "extract-2" for x in s) == 5 and len(s) == 7


@pytest.mark.parametrize("retry", ["transport", "json"])
async def test_forgotten_sample_cannot_be_retried_inside_model_call(conn, settings, redactor, retry):
    from agentscope.message import TextBlock
    from megent.eval.bg_bench import SamplesForgotten, drop_samples
    from megent.models.background import BackgroundModel
    from tests.fakes import FakeKeychain, UsageModel, http_error

    seed(conn, 4)
    seed(conn, 4, "route-2")
    settings.set("models.providers", [{"id": "anthropic", "kind": "anthropic", "context_size": 100000}])
    settings.set("models.slots", {"work": CUR, "background": CUR, "screen": None})

    def forget():
        forget_once(conn, [lambda: drop_samples(conn)])

    async def retry_delay(_):
        forget()

    step = ("error", http_error(503)) if retry == "transport" else ("ok", [TextBlock(text="invalid JSON")])
    model = UsageModel([step])
    if retry == "json":
        model.on_call = forget
    bg = BackgroundModel(conn, settings, FakeKeychain({"model:anthropic": "k" * 20}), redactor,
                         model_factory=lambda *a, **k: model, sleep=retry_delay)
    with pytest.raises(SamplesForgotten):
        await BgBench(conn, bg).run(CUR, NEW)
    assert len(model.calls) == 1
    assert conn.execute("SELECT count(*) FROM bg_samples").fetchone()[0] == 0


async def test_forget_after_counting_neither_reserves_nor_dispatches(conn, settings, redactor):
    from megent.eval.bg_bench import SamplesForgotten, drop_samples
    from megent.harness.budget import Budget
    from megent.models.background import BackgroundModel
    from tests.fakes import FakeKeychain, UsageModel

    seed(conn, 4)
    seed(conn, 4, "route-2")
    settings.set("models.providers", [{"id": "anthropic", "kind": "anthropic", "context_size": 100000}])
    settings.set("models.slots", {"work": CUR, "background": CUR, "screen": None})
    counts = []

    class ForgetOnCount(UsageModel):
        async def count_tokens(self, *_):
            counts.append(True)
            forget_once(conn, [lambda: drop_samples(conn)])
            return 10

    model = ForgetOnCount()
    bg = BackgroundModel(conn, settings, FakeKeychain({"model:anthropic": "k" * 20}), redactor,
                         model_factory=lambda *a, **k: model, budget=Budget(conn, settings))
    with pytest.raises(SamplesForgotten):
        await BgBench(conn, bg).run(CUR, NEW)
    assert len(counts) == 1 and model.calls == []
    assert conn.execute("SELECT count(*) FROM model_reservations").fetchone()[0] == 0
