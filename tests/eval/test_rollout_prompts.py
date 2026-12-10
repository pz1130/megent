import pytest
from megent.eval.rollout import EvaluationChanged, Rollouts
from megent.harness.budget import Budget
from megent.prompts import CURRENT_TASK_PROMPT
from megent.prompts.book import PromptBook
from tests.eval.test_rollout import FakeExam


@pytest.fixture
def make(conn, settings, cards_n):
    cards, notifier, said = cards_n

    def _f(results=None, items=25):
        book = PromptBook(conn, settings)
        ex = FakeExam(settings, results or {})
        ex.items_count = lambda: items
        return Rollouts(conn, settings, ex, Budget(conn, settings), cards, notifier, book=book), ex, book

    return _f


def on_stage2(settings):
    settings.set("prompts.task_version", CURRENT_TASK_PROMPT)


async def test_tested_change_goes_through_exam(make, settings):
    on_stage2(settings)
    ro, ex, book = make()
    ex.finished[f"{CURRENT_TASK_PROMPT}|x|w|b"] = ["b1", "b2"]
    book.save("task.how_like_user.shared", {"text": "- 按 Alex 的说法写。"}, CURRENT_TASK_PROMPT)
    assert await ro.check_prompt() == "applied"
    assert [r[1] for r in ex.runs] == ["rollout_candidate"]
    assert settings.get("prompts.task_note") is None


async def test_no_exam_items_applies_user_set_directly(make, settings):
    on_stage2(settings)
    ro, ex, book = make(items=0)
    book.save("task.system", {"text": book.parts_of("task.system", CURRENT_TASK_PROMPT)["text"] + "\n多一句。"}, CURRENT_TASK_PROMPT)
    assert await ro.check_prompt() == "applied"
    assert settings.get("prompts.task_note")["note"] == "no_exam_items"


async def test_builtin_upgrade_without_items_still_waits(make, settings):
    settings.set("prompts.task_version", "stage2-1")
    ro, ex, book = make(items=0)
    assert await ro.check_prompt() is None
    assert settings.get("prompts.task_version") == "stage2-1"


async def test_rollback_to_used_set_is_direct(make, settings, tasks, history):
    on_stage2(settings)
    ro, ex, book = make(items=0)
    book.save("task.how_like_user.default", {"text": "跑命令。"}, book.editing_version("task.how_like_user.default"))
    await ro.check_prompt()                           # 直接换上（untested）
    tasks.create(history.new_session("p"), "以前的活", "client", prompt_version=CURRENT_TASK_PROMPT)   # 当前内置跑过任务 = 用过
    book.set_latest(CURRENT_TASK_PROMPT)                       # 退回原来那套
    assert await ro.check_prompt() == "applied"
    assert settings.get("prompts.task_version") == CURRENT_TASK_PROMPT
    assert settings.get("prompts.task_note")["note"] == "rollback"


async def test_save_during_final_step_does_not_apply_stale_candidate(make, settings):
    on_stage2(settings)
    ro, ex, book = make()
    ex.finished[f"{CURRENT_TASK_PROMPT}|x|w|b"] = ["b1", "b2"]
    book.save("task.how_like_user.shared", {"text": "- 一版。"}, CURRENT_TASK_PROMPT)
    first = book.latest_set()
    real_compare = ex.compare

    def compare_then_save(cur, new):
        # 模拟接口：考试最后一步时 Alex 又存了一版，接口存完立刻作废旧候选
        book.save("task.how_like_user.shared", {"text": "- 二版。"}, book.editing_version("task.how_like_user.shared"))
        assert ro.supersede_stale() == []             # 这次没有估价卡片要作废
        return real_compare(cur, new)

    ex.compare = compare_then_save
    with pytest.raises(EvaluationChanged):
        await ro.check_prompt()
    assert settings.get("prompts.task_version") == CURRENT_TASK_PROMPT
    row = ro.conn.execute("SELECT status FROM rollouts WHERE candidate=?", (first,)).fetchone()
    assert row[0] == "superseded"


async def test_retest_after_kept(make, settings):
    on_stage2(settings)
    ro, ex, book = make({})
    book.save("task.how_like_user.shared", {"text": "- 一版。"}, CURRENT_TASK_PROMPT)
    ex.results[book.latest_set() + "|x|w|b"] = [("score", 0.8, 0.6)]
    ex.finished[f"{CURRENT_TASK_PROMPT}|x|w|b"] = ["b1", "b2"]
    assert await ro.check_prompt() == "waiting_you"
    assert await ro.decide(False)
    assert ro.retest() is True
    assert await ro.check_prompt() == "waiting_you"   # 又考了一遍


async def test_discard_pending(make, settings):
    on_stage2(settings)
    ro, ex, book = make()
    book.save("task.how_like_user.shared", {"text": "- 一版。"}, CURRENT_TASK_PROMPT)
    assert ro.discard_pending() is True
    assert book.latest_set() == CURRENT_TASK_PROMPT and await ro.check_prompt() is None


async def test_discard_does_not_block_builtin_upgrade(make, settings, monkeypatch):
    import megent.prompts.book as bk
    ro, ex, book = make()                             # 新库：在用 stage1-1，内置升级 stage2-2 还没换上
    book.save("task.how_like_user.shared", {"text": "（系统说明）快交付。"}, book.editing_version("task.how_like_user.shared"))
    assert ro.discard_pending() is True
    assert settings.get("prompts.task_latest") is None
    assert book.candidate() == bk.CURRENT_TASK_PROMPT
    monkeypatch.setattr(bk, "CURRENT_TASK_PROMPT", "stage2-3")   # 程序再升级一次
    assert book.candidate() == "stage2-3"


async def test_discard_on_user_set_keeps_user_set(make, settings):
    on_stage2(settings)
    ro, ex, book = make(items=0)
    book.save("task.how_like_user.default", {"text": "跑命令。"}, book.editing_version("task.how_like_user.default"))
    assert await ro.check_prompt() == "applied"      # untested → 直接换上用户那套
    user_set = settings.get("prompts.task_version")
    book.save("task.how_like_user.shared", {"text": "- 一版。"}, book.editing_version("task.how_like_user.shared"))
    assert ro.discard_pending() is True
    assert settings.get("prompts.task_latest") == user_set


async def test_user_edit_on_old_base_does_not_skip_upgrade_exam(make, settings, conn):
    import json
    conn.execute("INSERT INTO prompt_sets (version, base_default, items, created_at) VALUES (?,?,?,?)",
                 ("old.u1", "stage2-1", json.dumps({}), "x"))
    settings.set("prompts.task_version", "old.u1")
    ro, ex, book = make(items=0)
    book.save("task.how_like_user.default", {"text": "跑命令。"}, book.editing_version("task.how_like_user.default"))
    assert await ro.check_prompt() is None
    assert settings.get("prompts.task_version") == "old.u1"
    ro2, ex2, book2 = make(items=25)
    ex2.finished["old.u1|x|w|b"] = ["b1", "b2"]
    assert await ro2.check_prompt() == "applied"
    assert ex2.runs != []                            # 换底子要考试，不能当 untested 直接换
    assert settings.get("prompts.task_note") is None
