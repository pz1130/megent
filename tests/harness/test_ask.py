# tests/harness/test_ask.py
import pytest
from agentscope.message import ToolResultState
from megent.cards import CardService, FREE_TEXT
from megent.harness.ask import AskService, QUESTION_CARD
from megent.harness.plan import PlanStore
from megent.harness.turns import TurnControl
from megent.history.rebuild import rebuild
from megent.history.store import EntryKind as K
from megent.outbox import Notifier, render_text
from megent.tasks.store import TaskState as S

@pytest.fixture
def env(conn, tasks, history):
    async def push(m, p): pass
    n = Notifier(conn, lambda: [], push)
    cards = CardService(conn, n, push)
    plans = PlanStore(conn)
    woke = []
    ask = AskService(conn, tasks, history, cards, plans, wake=lambda: woke.append(1))
    t = tasks.create(history.new_session("pending"), "审计邮件", "client", prompt_version="stage2-1")
    tasks.transition(t.id, S.RUNNING, "s")
    lease = tasks.issue_lease(t.id)
    return ask, cards, plans, t, lease, woke, tasks.config(t.id)

ARGS = {"question": "附件用 PDF 还是 Word？", "options": [{"label": "PDF", "consequence": "对方不能改"},
        {"label": "Word", "consequence": "对方能改"}], "recommendation": "PDF", "blocking_step": 2}

async def commit(outcome, conn):
    from megent.db import transaction
    with transaction(conn):
        return outcome.commit() if outcome.commit else []

async def test_card_has_four_things(env, conn):
    ask, cards, plans, t, lease, woke, cfg = env
    plans.save(t.id, [{"text": "整理", "done": True}, {"text": "转格式", "done": False}])
    out = await ask.tool(lease, cfg, ARGS, 1)
    await commit(out, conn)
    card = ask.open_card(t.id)
    text = render_text(card.prompt)
    assert "附件用 PDF 还是 Word？" in text and "对方不能改" in text and "我的建议：PDF" in text
    assert "第 2 步：转格式" in text and "也可以直接打字回答" in text
    assert [o.label for o in card.options] == ["PDF", "Word"]

async def test_only_one_open_question(env, conn):
    ask, cards, plans, t, lease, woke, cfg = env
    await commit(await ask.tool(lease, cfg, ARGS, 1), conn)
    second = await ask.tool(lease, cfg, ARGS, 2)
    assert second.state == ToolResultState.ERROR and "已经有一张问题卡" in second.text

async def test_reply_end_with_open_question_parks(env, conn, tasks):
    ask, cards, plans, t, lease, woke, cfg = env
    await commit(await ask.tool(lease, cfg, ARGS, 1), conn)
    assert ask.end_hook(lease, cfg, "等你回答") == {"action": "exit"}
    assert tasks.get(t.id).state is S.WAITING_ANSWER

async def test_answer_after_parked_records_and_requeues(env, conn, tasks, history):
    ask, cards, plans, t, lease, woke, cfg = env
    await commit(await ask.tool(lease, cfg, ARGS, 1), conn)
    ask.end_hook(lease, cfg, "")
    card = ask.open_card(t.id)
    await cards.answer(card.id, "o2", "feishu")
    task = tasks.get(t.id)
    assert task.state is S.QUEUED and task.resume_priority == 2 and woke
    last = history.path_to_root(t.session_id)[-1]
    assert last.kind is K.USER_MESSAGE and last.content["text"] == "Word" and last.channel == "feishu"
    assert "（回答问题卡：附件用 PDF 还是 Word？）" in rebuild(history, t.session_id).context[-1].get_text_content()

async def test_typed_answer_while_still_running_goes_in_next_step(env, conn, tasks, history):
    ask, cards, plans, t, lease, woke, cfg = env
    await commit(await ask.tool(lease, cfg, ARGS, 1), conn)
    card = ask.open_card(t.id)
    await cards.answer(card.id, FREE_TEXT, "client", text="都要，各一份")
    assert tasks.get(t.id).state is S.RUNNING
    assert [e.kind for e in history.path_to_root(t.session_id)].count(K.USER_MESSAGE) == 0
    add = ask.step_hook(lease, cfg)
    assert add.inputs[0]["text"] == "都要，各一份"
    assert ask.step_hook(lease, cfg) is None              # 只送一次

async def test_free_text_refused_on_cards_without_it(conn):
    async def push(m, p): pass
    cards = CardService(conn, Notifier(conn, lambda: [], push), push)
    from megent.cards import CardOption
    cid = await cards.create(None, "test", {"text": "x"}, [CardOption(id="a", label="A")])
    with pytest.raises(ValueError):
        await cards.answer(cid, FREE_TEXT, "client", text="随便")

async def test_paused_while_waiting_then_answered_waits_for_continue(env, conn, tasks):
    ask, cards, plans, t, lease, woke, cfg = env
    await commit(await ask.tool(lease, cfg, ARGS, 1), conn)
    ask.end_hook(lease, cfg, "")
    tasks.pause(t.id, "user", "pause_all")
    await cards.answer(ask.open_card(t.id).id, "o1", "client")
    assert tasks.get(t.id).state is S.PAUSED
    assert tasks.unpause(t.id) is S.QUEUED

async def test_legacy_task_not_handled(env, tasks, history):
    ask, cards, plans, t, lease, woke, cfg = env
    old = tasks.create(history.new_session("pending"), "老任务", "client", prompt_version="stage1-1")
    assert ask.end_hook(lease, tasks.config(old.id), "x") is None


async def test_answer_already_in_memory_is_evidence(env, conn, memory, index, draft_of, materials, history):
    from megent.history.search import HistorySearch
    from megent.memory.recall import Recall
    from megent.weekly.evidence import Evidence

    ask, cards, plans, t, lease, woke, cfg = env
    rec = memory.create("mem-1", draft_of("PDF", drawer="personal", block="working")).record_id
    index.run_once()
    ask.recall = Recall(conn, memory, HistorySearch(conn), materials, history)
    ask.evidence = Evidence(conn)
    await commit(await ask.tool(lease, cfg, ARGS, 1), conn)
    ask.end_hook(lease, cfg, "")
    card = ask.open_card(t.id)
    await cards.answer(card.id, "o1", "client")
    rows = conn.execute("SELECT kind, ref FROM reflect_evidence").fetchall()
    assert ("needless_question", f"question:{card.id}") in rows
    detail = conn.execute("SELECT detail FROM reflect_evidence WHERE ref=?", (f"question:{card.id}",)).fetchone()[0]
    assert rec in detail

