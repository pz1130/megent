import pytest
from megent.prompts import catalog, builtin
from megent.prompts.book import PromptBook, install
from megent.prompts.templates import load


@pytest.fixture
def book(conn, settings):
    b = PromptBook(conn, settings)
    install(b)
    yield b
    install(None)


def test_load_follows_book(book):
    p = catalog.default_parts("bg.route")
    book.save("bg.route", {**p, "system": p["system"] + "\n新规矩。"}, "route-2")
    assert load("route").version == "route-2.u1" and load("route").system.endswith("新规矩。")


def test_without_book_defaults():
    assert load("route").version == "route-2"
    assert builtin.JSON_RETRY.startswith("上一次的输出不是合格的 JSON")


def test_cached_template_holders_read_fresh(book):
    from megent.memory.sketch import Sketch
    s = Sketch.__new__(Sketch)                       # 不跑构造：只看 _template 是不是每次现取
    p = catalog.default_parts("bg.sketch")
    base = catalog.default_version("bg.sketch")
    v = book.save("bg.sketch", {**p, "system": p["system"] + "\n短一点。"}, base)
    assert s._template.version == v and s._template.system.endswith("短一点。")


async def test_json_retry_text_is_fixed(book, conn, settings, redactor):
    from agentscope.message import TextBlock
    from megent.models.background import BackgroundModel
    from tests.fakes import FakeKeychain, UsageModel

    cur = {"provider": "anthropic", "model": "m1"}
    settings.set("models.providers", [{"id": "anthropic", "kind": "anthropic", "context_size": 100000, "base_url": None}])
    settings.set("models.slots", {"work": cur, "background": cur, "screen": None})
    model = UsageModel([("ok", [TextBlock(text="not json")]), ("ok", [TextBlock(text='{"ok": true}')])])
    bg = BackgroundModel(conn, settings, FakeKeychain({"model:anthropic": "k" * 20}), redactor,
                         model_factory=lambda *a, **k: model)
    data, _ = await bg.complete_json("j1", "t-1", "sys", "usr", {"type": "object", "required": ["ok"]})
    assert data == {"ok": True}
    assert model.calls[1]["messages"][-1].get_text_content() == "usr\n\n" + builtin.JSON_RETRY
