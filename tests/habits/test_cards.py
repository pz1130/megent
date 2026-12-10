# tests/habits/test_cards.py
import itertools
import pytest
from megent.cards import CardService
from megent.habits.cards import HabitCards
from megent.outbox import Notifier, render_text
from tests.fakes import FakeBg

_ref = itertools.count(1)

def obs(conn, n, aspect="wording", observed="不写 We agree", support_only=0, against=None, recipient="wang@b.com",
        ref=None, purpose="reply", language="zh", occasion=None, supports=None):
    # 默认每行一个不同的来源（不同的草稿比对）、没有 occasion（按来源算次数）；给了 ref 就都算同一次比对，给了 occasion 就都算同一件活
    for _ in range(n):
        conn.execute("INSERT INTO habit_observations (drawer, task_type, recipient, purpose, language, aspect, observed,"
                     " source, source_ref, occasion, support_only, supports_habit, against_habit, template_version, created_at)"
                     " VALUES ('work','email',?,?,?,?,?,'mail_diff',?,?,?,?,?,'habit-observe-2','x')",
                     (recipient, purpose, language, aspect, observed, ref or str(next(_ref)), occasion, support_only,
                      supports, against))

@pytest.fixture
def env(conn, memory, history, settings):
    async def push(m, p): pass
    n = Notifier(conn, lambda: [], push)
    cards = CardService(conn, n, push)
    bg = FakeBg([])
    return HabitCards(conn, memory, history, cards, bg, settings), cards, bg, conn

PROPOSAL = {"consistent": True, "practice": "给审计的回复不写 We agree", "context": "审计回复",
            "counter_examples": 0, "suggested_category": "审计"}

async def test_three_consistent_make_one_card(env):
    hc, cards, bg, conn = env
    obs(conn, 2)
    assert await hc.run_once() == 0 and bg.calls == []
    obs(conn, 1)
    bg.outputs = [PROPOSAL]
    assert await hc.run_once() == 1
    card = cards.open_cards()[0]
    text = render_text(card.prompt)
    assert "给审计的回复不写 We agree" in text and "依据：3 次" in text
    assert [o.id for o in card.options] == ["accept", "edit", "reject", "never"]

async def test_accepted_habit_without_category_is_scoped_to_recipient(env):
    hc, cards, bg, conn = env
    obs(conn, 3, recipient="wang@b.com")
    bg.outputs = [{**PROPOSAL, "suggested_category": None}]
    await hc.run_once()
    await cards.answer(cards.open_cards()[0].id, "accept", "client")
    assert conn.execute("SELECT audience, recipient, recipient_category FROM habits").fetchone() == \
        ("recipient", "wang@b.com", None)

async def test_learning_paused_makes_no_new_cards(env, settings):
    """证据攒够了，但学习暂停了 / 这类关了：不调模型、不出卡；跑到一半暂停的也不出。"""
    hc, cards, bg, conn = env
    obs(conn, 3)
    settings.set("habits.learning", {"paused": True, "off_types": []})
    assert await hc.run_once() == 0 and bg.calls == [] and cards.open_cards() == []
    settings.set("habits.learning", {"paused": False, "off_types": ["email"]})
    assert await hc.run_once() == 0 and bg.calls == []
    settings.set("habits.learning", {"paused": False, "off_types": []})
    class PauseMidway(FakeBg):
        async def complete_json(self, *a, **k):
            settings.set("habits.learning", {"paused": True, "off_types": []})
            return await super().complete_json(*a, **k)
    hc.bg = PauseMidway([PROPOSAL])
    assert await hc.run_once() == 0 and cards.open_cards() == []
    assert conn.execute("SELECT count(*) FROM habit_observations WHERE used_in_card IS NOT NULL").fetchone()[0] == 0

async def test_one_comparison_is_one_piece_of_evidence(env):
    hc, cards, bg, conn = env
    obs(conn, 3, ref="d1")                                  # 同一次修改记了三行
    assert await hc.run_once() == 0 and bg.calls == []
    obs(conn, 2, ref="d2"); obs(conn, 1, observed="不写 We agree，写 Noted", ref="d2")
    assert await hc.run_once() == 0                          # 两次修改，还不够
    obs(conn, 1, ref="d3")
    bg.outputs = [PROPOSAL]
    assert await hc.run_once() == 1
    assert "依据：3 次" in render_text(cards.open_cards()[0].prompt)

async def test_revision_also_counts_sources(env, memory):
    hc, cards, bg, conn = env
    obs(conn, 3); bg.outputs = [PROPOSAL]
    await hc.run_once(); await cards.answer(cards.open_cards()[0].id, "accept", "client")
    old = conn.execute("SELECT record_id FROM habits").fetchone()[0]
    assert conn.execute("SELECT evidence FROM habits").fetchone()[0] == 3
    obs(conn, 3, observed="开头写 We agree", against=old, ref="d9")   # 一次修改里三处反着来
    assert await hc.run_once() == 0

async def test_three_sources_in_one_job_are_one_time(env):
    """同一件活里两句反馈加一次改稿：只算 1 次，不能做一件活就出卡（第 24 轮审阅）。"""
    hc, cards, bg, conn = env
    obs(conn, 3, occasion="t_1")                             # 三个不同的来源，同一件活
    assert await hc.run_once() == 0 and bg.calls == []
    obs(conn, 1, occasion="t_2")
    assert await hc.run_once() == 0                          # 两件活，还不够
    obs(conn, 1, occasion="t_3")
    bg.outputs = [PROPOSAL]
    assert await hc.run_once() == 1
    assert "依据：3 次" in render_text(cards.open_cards()[0].prompt)

async def test_observations_supporting_an_existing_habit_never_start_a_new_card(env):
    hc, cards, bg, conn = env
    obs(conn, 3, supports="m_h1")                            # 观察模型认出这就是已有的那条
    assert await hc.run_once() == 0 and bg.calls == []

async def test_scene_that_already_has_a_habit_gets_no_second_one(env):
    """认可了一条以后，同一场合同一方面又攒了 3 次没标反着来的观察：不再提一条并存的新习惯（第 24 轮审阅）。"""
    hc, cards, bg, conn = env
    obs(conn, 3); bg.outputs = [{**PROPOSAL, "suggested_category": None}]
    await hc.run_once(); await cards.answer(cards.open_cards()[0].id, "accept", "client")
    calls = len(bg.calls)
    obs(conn, 3, observed="结尾写 Best regards")
    assert await hc.run_once() == 0 and len(bg.calls) == calls and cards.open_cards() == []
    obs(conn, 3, aspect="length", observed="不超过五行")       # 另一个方面照常能提
    bg.outputs = [{**PROPOSAL, "practice": "给审计的回复不超过五行", "suggested_category": None}]
    assert await hc.run_once() == 1

async def test_support_only_observations_never_start_a_card(env):
    hc, cards, bg, conn = env
    obs(conn, 5, support_only=1)
    assert await hc.run_once() == 0 and bg.calls == []

async def test_accept_writes_confirmed_habit_and_category(env, memory):
    hc, cards, bg, conn = env
    obs(conn, 3); bg.outputs = [PROPOSAL]
    await hc.run_once()
    await cards.answer(cards.open_cards()[0].id, "accept", "feishu")
    rid = conn.execute("SELECT record_id FROM habits").fetchone()[0]
    rec = memory.get(rid)
    assert rec.type.value == "habit" and rec.confirmed and rec.content == "给审计的回复不写 We agree"
    assert conn.execute("SELECT category FROM recipient_categories WHERE recipient='wang@b.com'").fetchone()[0] == "审计"

async def test_non_work_category_dropped(env):
    hc, cards, bg, conn = env
    obs(conn, 3); bg.outputs = [{**PROPOSAL, "suggested_category": "老朋友"}]
    await hc.run_once()
    assert cards.open_cards()[0].data["suggested_category"] is None

async def test_never_blocks_the_kind(env):
    hc, cards, bg, conn = env
    obs(conn, 3); bg.outputs = [PROPOSAL]
    await hc.run_once()
    await cards.answer(cards.open_cards()[0].id, "never", "client")
    obs(conn, 3, observed="不写 We agree 而写 Noted")
    assert await hc.run_once() == 0

async def test_edit_then_typed_wording(env, memory):
    from megent.cards import FREE_TEXT
    hc, cards, bg, conn = env
    obs(conn, 3); bg.outputs = [PROPOSAL]
    await hc.run_once()
    await cards.answer(cards.open_cards()[0].id, "edit", "client")
    edit = [c for c in cards.open_cards() if c.kind == "habit_edit"][0]
    await cards.answer(edit.id, FREE_TEXT, "client", text="审计回复里不写 We agree，写 Noted")
    rid = conn.execute("SELECT record_id FROM habits").fetchone()[0]
    assert memory.get(rid).content == "审计回复里不写 We agree，写 Noted"

async def test_edit_card_can_go_back(env):
    hc, cards, bg, conn = env
    obs(conn, 3); bg.outputs = [PROPOSAL]
    await hc.run_once()
    first = cards.open_cards()[0]
    await cards.answer(first.id, "edit", "client")
    edit = [c for c in cards.open_cards() if c.kind == "habit_edit"][0]
    assert [o.id for o in edit.options] == ["back"]
    assert cards.client_view(edit.id)["draft"] == PROPOSAL["practice"]
    await cards.answer(edit.id, "back", "client")
    again = cards.open_cards()
    assert [c.kind for c in again] == ["habit"]
    assert again[0].prompt == first.prompt
    assert [o.id for o in again[0].options] == ["accept", "edit", "reject", "never"]
    assert "free_text" not in again[0].data and "draft" not in again[0].data
    await cards.answer(again[0].id, "accept", "client")
    assert conn.execute("SELECT count(*) FROM habits").fetchone()[0] == 1

async def test_different_purpose_or_language_never_pooled(env):
    """同一个收件人：2 封催款信 + 1 封节日问候 + 1 封英文催款信，不能凑成 3 次。"""
    hc, cards, bg, conn = env
    obs(conn, 2, purpose="chase"); obs(conn, 1, purpose="greeting"); obs(conn, 1, purpose="chase", language="en")
    assert await hc.run_once() == 0 and bg.calls == []
    obs(conn, 1, purpose="chase")
    bg.outputs = [PROPOSAL]
    assert await hc.run_once() == 1
    card = cards.open_cards()[0]
    assert len(card.data["obs_ids"]) == 3
    await cards.answer(card.id, "accept", "client")
    assert tuple(conn.execute("SELECT purpose, language FROM habits").fetchone()) == ("chase", "zh")

async def test_never_blocks_only_that_scene(env):
    hc, cards, bg, conn = env
    obs(conn, 3, purpose="chase"); bg.outputs = [PROPOSAL]
    await hc.run_once()
    await cards.answer(cards.open_cards()[0].id, "never", "client")
    obs(conn, 3, purpose="greeting"); bg.outputs = [PROPOSAL]
    assert await hc.run_once() == 1                                     # 问候信是另一个场合，照样能提

async def test_card_not_made_when_observations_cleared_while_waiting(env):
    hc, cards, bg, conn = env
    obs(conn, 3)
    class ClearingBg(FakeBg):
        async def complete_json(self, *a, **k):
            out = await super().complete_json(*a, **k)
            conn.execute("DELETE FROM habit_observations")          # 等模型的时候你清空了
            return out
    hc.bg = ClearingBg([PROPOSAL])
    assert await hc.run_once() == 0 and cards.open_cards() == []

async def test_revision_card_supersedes(env, memory):
    hc, cards, bg, conn = env
    obs(conn, 3); bg.outputs = [PROPOSAL]
    await hc.run_once(); await cards.answer(cards.open_cards()[0].id, "accept", "client")
    old = conn.execute("SELECT record_id FROM habits").fetchone()[0]
    obs(conn, 3, observed="开头写 We agree", against=old)
    bg.outputs = [{**PROPOSAL, "practice": "给审计的回复可以写 We agree"}]
    assert await hc.run_once() == 1
    await cards.answer([c for c in cards.open_cards() if c.kind == "habit_revise"][0].id, "accept", "client")
    assert memory.get(old).status.value == "superseded"


async def test_forgetting_a_draft_invalidates_edit_card(env):
    from megent.cards import FREE_TEXT, CardStatus
    from megent.habits.observe import drop_for_drafts

    hc, cards, bg, conn = env
    for ref in ("701", "702", "703"):
        obs(conn, 1, ref=ref)
    bg.outputs = [PROPOSAL]
    assert await hc.run_once() == 1
    await cards.answer(cards.open_cards()[0].id, "edit", "client")
    edit = cards.open_cards()[0]
    assert drop_for_drafts(conn, [702]) == 1
    assert cards.get(edit.id).status is CardStatus.VOID
    assert PROPOSAL["practice"] not in render_text(cards.get(edit.id).prompt)
    answer = await cards.answer(edit.id, FREE_TEXT, "client", text="迟到的修改")
    assert not answer.accepted
    assert conn.execute("SELECT count(*) FROM habits").fetchone()[0] == 0
