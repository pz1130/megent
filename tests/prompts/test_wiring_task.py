import pytest
from megent.harness.turns import HARNESS2_GROUPS
from megent.memory.recall import Layer1
from megent.prompts import CURRENT_TASK_PROMPT, compose_system_prompt, task_text
from megent.prompts.book import PromptBook, install

L1 = Layer1("", (), "")


@pytest.fixture
def book(conn, settings):
    b = PromptBook(conn, settings)
    install(b)
    yield b
    install(None)


def compose(v, **kw):
    return compose_system_prompt(v, drawer="work", project=None, lang="zh-Hans",
                                 layer1=L1, **kw)


def test_defaults_unchanged_without_book():
    install(None)
    before = compose("stage2-1")
    assert "你是用户的分身" in before


def test_how_like_user_join_survives_missing_newline(book):
    book.save("task.how_like_user.default", {"text": "- 先查再做"}, CURRENT_TASK_PROMPT)   # 没有结尾换行
    text = compose(book.latest_set())
    assert "- 先查再做\n- 替用户写的东西" in text


def test_running_task_keeps_its_set_text(book, tasks):
    """任务按自己开工时的那套取系统说明；Alex 改了以后新任务才用新的。"""
    old_text = task_text("task.how_like_user.shared", CURRENT_TASK_PROMPT)
    book.save("task.how_like_user.shared", {"text": "（系统说明）快交付！"}, CURRENT_TASK_PROMPT)
    assert task_text("task.how_like_user.shared", CURRENT_TASK_PROMPT) == old_text
    assert task_text("task.how_like_user.shared", book.latest_set()) == "（系统说明）快交付！"


def test_tool_specs_use_builtin_descriptions():
    from megent.prompts import builtin
    from megent.tools.registry import ToolRegistry
    by = {s.name: s.description for s in ToolRegistry().specs(["memory", "files_and_shell"])}
    assert by["SearchMemory"] == builtin.TOOL_DESCRIPTIONS["SearchMemory"]
    assert by["Read"]
