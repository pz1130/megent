import asyncio, json
import pytest
from agentscope.message import TextBlock
from megent.models.background import BackgroundModel, BadModelOutput, cost_of, format_cost
from megent.models.catalog import Slot
from megent.models.gateway import ModelFatal
from tests.fakes import FakeKeychain, UsageModel, http_error

SCHEMA = {"type": "object", "required": ["n"], "properties": {"n": {"type": "integer"}}}

@pytest.fixture
def setup(conn, settings, redactor):
    settings.set("models.providers", [{"id": "anthropic", "kind": "anthropic", "context_size": 200000}])
    settings.set("models.slots", {"work": {"provider": "anthropic", "model": "w"},
                                  "background": None, "screen": None})
    def make(script, usage=(1000, 200)):
        model = UsageModel(script, usage)
        bg = BackgroundModel(conn, settings, FakeKeychain({"model:anthropic": "sk-ant-api03-" + "k" * 40}),
                             redactor, model_factory=lambda cfg, name, key, **kwargs: model, sleep=lambda s: asyncio.sleep(0))
        return bg, model
    return make

async def test_complete_logs_usage_and_template(setup, conn):
    bg, model = setup([("ok", [TextBlock(text="你好")])])
    r = await bg.complete("extract:task:t_1", "extract-1", "系统", "数据")
    assert (r.text, r.input_tokens, r.output_tokens, r.model) == ("你好", 1000, 200, "w")    # 后台没设：用干活的
    row = conn.execute("SELECT job, template_version, slot, provider, model, input_tokens, output_tokens, ok "
                       "FROM model_calls").fetchone()
    assert row == ("extract:task:t_1", "extract-1", "background", "anthropic", "w", 1000, 200, 1)

async def test_background_request_redacted(setup):
    bg, model = setup([("ok", [TextBlock(text="ok")])])
    await bg.complete("j", "t-1", "系统", "材料里有 sk-ant-api03-" + "z" * 40)
    assert "zzzzzzzz" not in repr(model.calls[0]["messages"])

async def test_retry_then_ok(setup, conn):
    bg, model = setup([("error", http_error(503)), ("ok", [TextBlock(text="ok")])])
    assert (await bg.complete("j", "t-1", "s", "u")).text == "ok"
    assert [r[0] for r in conn.execute("SELECT ok FROM model_calls ORDER BY id")] == [0, 1]

async def test_fatal_not_retried(setup):
    bg, model = setup([("error", http_error(401))])
    with pytest.raises(ModelFatal):
        await bg.complete("j", "t-1", "s", "u")
    assert len(model.calls) == 1

async def test_json_parsed_and_fenced_ok(setup):
    fence = "`" * 3                                    # 不在计划里直接写三个反引号，免得打断文档的代码块
    bg, _ = setup([("ok", [TextBlock(text=fence + 'json\n{"n": 3}\n' + fence)])])
    data, _ = await bg.complete_json("j", "t-1", "s", "u", SCHEMA)
    assert data == {"n": 3}

async def test_invalid_json_retried_once_then_error(setup):
    bg, model = setup([("ok", [TextBlock(text="不是 JSON")]), ("ok", [TextBlock(text='{"n": "x"}')])])
    with pytest.raises(BadModelOutput):
        await bg.complete_json("j", "t-1", "s", "u", SCHEMA)
    assert len(model.calls) == 2

async def test_cancel_job(setup):
    bg, model = setup([("hang", 30)])
    t = asyncio.create_task(bg.complete("import:im_1:full", "t-1", "s", "u"))
    await asyncio.sleep(0.05)
    assert bg.cancel_job("import:im_1") == 1
    with pytest.raises(asyncio.CancelledError):
        await t

async def test_spent_and_cost(setup, settings):
    bg, _ = setup([("ok", [TextBlock(text="a")]), ("ok", [TextBlock(text="b")])], usage=(1_000_000, 100_000))
    await bg.complete("import:im_1:trial", "t-1", "s", "u")
    await bg.complete("import:im_1:trial", "t-1", "s", "u")
    s = bg.spent("import:im_1")
    assert (s.input_tokens, s.output_tokens, s.cost) == (2_000_000, 200_000, None)
    assert "2,200,000" in format_cost(s)
    settings.set("models.prices", {"anthropic": {"input_per_mtok": 3, "output_per_mtok": 15, "currency": "USD"}})
    s = bg.spent("import:im_1")
    assert (round(s.cost, 2), s.currency) == (9.0, "USD")        # 2×3 + 0.2×15
    assert format_cost(s) == "9.00 USD"
    assert cost_of(settings, "nobody", 10, 10) is None


async def test_spent_prefix_treats_underscore_as_literal(setup):
    bg, _ = setup([("ok", [TextBlock(text="a")]), ("ok", [TextBlock(text="b")])])
    await bg.complete("import:im_1:trial", "t-1", "s", "u")
    await bg.complete("import:imX1:trial", "t-1", "s", "u")
    assert bg.spent("import:im_1:").input_tokens == 1000


async def test_budgeted_interrupted_background_response_retries(setup, conn, settings):
    from megent.harness.budget import Budget

    bg, model = setup([
        ("interrupted", [TextBlock(text="partial")]),
        ("ok", [TextBlock(text="complete")]),
    ])
    bg._budget = Budget(conn, settings)
    response = await bg.complete("extract:1", "extract-1", "system", "data")
    assert response.text == "complete" and len(model.calls) == 2
    assert conn.execute("SELECT status FROM model_reservations ORDER BY id").fetchall() == [
        ("released",), ("settled",),
    ]
    assert conn.execute("SELECT ok, cause FROM model_calls ORDER BY id").fetchall() == [
        (0, "stream_interrupted"), (1, None),
    ]


async def test_benchmark_samples_capture_the_redacted_request_and_keep_latest(setup, conn):
    from megent.harness.limits import BG_SAMPLE_KEEP

    bg, model = setup([("ok", [TextBlock(text='{"n": 1}')])] * (BG_SAMPLE_KEEP + 3))
    for i in range(BG_SAMPLE_KEEP + 2):
        await bg.complete_json("route:t1", "route-2", "route", f"input {i} sk-ant-{'z' * 40}", SCHEMA)
    await bg.complete_json("exam:run", "exam-score-1", "test", "excluded", SCHEMA)

    rows = conn.execute("SELECT template_version,system,user,schema FROM bg_samples ORDER BY id").fetchall()
    assert len(rows) == BG_SAMPLE_KEEP
    for i, (template, system, user, schema) in enumerate(rows, 2):
        submitted = model.calls[i]["messages"]
        assert template == "route-2" and json.loads(schema) == SCHEMA
        assert (system, user) == (submitted[0].content[0].text, submitted[1].content[0].text)
        assert "z" * 40 not in user


async def test_background_override_runs_one_model_without_changing_slot(setup, conn, settings):
    bg, _ = setup([("ok", [TextBlock(text='{"n": 1}')])])
    data, result = await bg.complete_json("bench:1:new", "route-2", "s", "u", SCHEMA,
                                         model_override={"provider": "anthropic", "model": "candidate/2026"})
    assert data == {"n": 1} and result.model == "candidate/2026"
    assert settings.get("models.slots")["background"] is None
    assert conn.execute("SELECT template_version, slot, model FROM model_calls").fetchall() == [
        ("route-2", "background", "candidate/2026"),
    ]
    assert conn.execute("SELECT count(*) FROM bg_samples").fetchone()[0] == 0
