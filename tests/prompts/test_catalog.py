import pytest
from megent.prompts import catalog as c
from megent.prompts.templates import ALL_IDS


def test_item_count_and_order():
    ids = list(c.items())
    assert len(ids) == 31
    assert ids[:4] == ["task.system", "task.how_like_user.default",
                       "task.how_like_user.lookup_first", "task.how_like_user.shared"]
    assert ids[4:] == [f"bg.{t}" for t in ALL_IDS]
    assert {i.kind for i in c.items().values()} == {"task", "bg"}


def test_fixed_texts_are_not_items():
    ids = set(c.items())
    for prefix in ("tool.", "task.note.", "task.label.", "task.head.", "task.group.", "other."):
        assert not any(i.startswith(prefix) for i in ids), prefix
    assert "task.not_available" not in ids


def test_tested_items_are_exactly_what_the_exam_sees():
    tested = {i for i, it in c.items().items() if it.tested}
    assert tested == {"task.system", "task.how_like_user.default", "task.how_like_user.lookup_first",
                      "task.how_like_user.shared"}


def test_default_versions():
    from megent.prompts import CURRENT_TASK_PROMPT
    assert c.default_version("bg.route") == "route-2"
    assert c.default_version("task.how_like_user.shared") == CURRENT_TASK_PROMPT


def test_default_parts():
    route = c.default_parts("bg.route")
    assert set(route) == {"system", "user"} and "$tasks" in route["user"]
    assert c.default_parts("task.system")["text"].startswith("## 你是谁")
    assert c.default_parts("task.system", "stage1-1")["text"] == c.default_parts("task.system")["text"]


def test_placeholders_dollar_and_brace():
    assert c.placeholders("dollar", "a $x ${y} $$z") == {"x", "y"}
    assert c.placeholders("none", "$ { 随便") == set()
    with pytest.raises(c.PlaceholderSyntax):
        c.placeholders("dollar", "价格 $ 5")


def test_check_missing_extra_syntax_empty():
    base = c.default_parts("bg.route")
    ok = dict(base)
    assert c.check("bg.route", ok) == []
    bad = {"system": base["system"] + " $oops", "user": base["user"].replace("$tasks", "")}
    errs = {e.part: e for e in c.check("bg.route", bad)}
    assert errs["system"].extra == ("oops",)
    assert errs["user"].missing == ("tasks",)
    assert c.check("bg.route", {"system": "  ", "user": base["user"]})[0].empty
    assert c.check("bg.route", {"system": "x $", "user": base["user"]})[0].syntax


def test_check_moving_placeholder_between_parts_is_rejected():
    base = c.default_parts("bg.route")
    moved = {"system": base["system"] + "\n$text", "user": base["user"].replace("$text", "")}
    errs = {e.part: e for e in c.check("bg.route", moved)}
    assert errs["system"].extra == ("text",) and errs["user"].missing == ("text",)


def test_check_too_long_and_wrong_parts():
    assert c.check("task.how_like_user.shared", {"text": "x" * 50_001})[0].too_long
    with pytest.raises(ValueError):
        c.check("bg.route", {"text": "x"})


def test_every_default_round_trips():
    for i in c.items():
        assert c.check(i, c.default_parts(i)) == [], i
