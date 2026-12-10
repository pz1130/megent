# tests/habits/test_apply.py
from types import SimpleNamespace

import pytest

from megent.drawers import Drawer
from megent.habits.apply import HabitApplier
from megent.memory.recall import Recall, Scope
from megent.history.search import HistorySearch

def habit(conn, rid, content, drawer="work", task_type="email", category=None, paused=0, evidence=3, recipient=None,
          purpose="reply", language="zh", aspect="wording"):
    audience = "recipient" if recipient else ("category" if category else "all")
    conn.execute("INSERT INTO memory_records (id, version, type, content, drawer, block, status, confirmed, created_at, updated_at)"
                 " VALUES (?, 1, 'habit', ?, ?, 'speaking', 'active', 1, 'x', 'x')", (rid, content, drawer))
    conn.execute("INSERT INTO habits (record_id, drawer, task_type, audience, recipient, recipient_category, purpose, language,"
                 " aspect, evidence, paused, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'x')",
                 (rid, drawer, task_type, audience, recipient, category, purpose,
                  None if aspect == "language" else language, aspect, evidence, paused))

def profile(conn, task_id, task_type="email", category="审计", recipient=None, purpose="reply", language="zh"):
    conn.execute("INSERT INTO task_profiles (task_id, task_type, recipient, recipient_category, purpose, language,"
                 " template_version, created_at) VALUES (?, ?, ?, ?, ?, ?, 'task-profile-1', 'x')",
                 (task_id, task_type, recipient, category, purpose, language))

@pytest.fixture
def recall(conn, memory, history):
    r = Recall(conn, memory, HistorySearch(conn), None, history)
    r.habits = HabitApplier(conn, memory)                       # layer1 靠它带习惯
    return r

def test_layer1_includes_matching_habits_and_counts_them(conn, memory, recall, tasks, history):
    t = tasks.create(history.new_session("pending"), "回审计", "client", drawer=Drawer.WORK)
    profile(conn, t.id)
    habit(conn, "m_a", "审计回复不写 We agree", category="审计")
    habit(conn, "m_b", "给同事的消息随意些", task_type="message")
    habit(conn, "m_c", "称呼用王总", category="上级")
    habit(conn, "m_d", "停用了的", paused=1)
    l1 = recall.layer1(Scope(t.id, "work"))
    assert "审计回复不写 We agree" in l1.text and "随意些" not in l1.text and "王总" not in l1.text and "停用了的" not in l1.text
    assert conn.execute("SELECT object_id FROM context_ledger WHERE task_id=? AND kind='habit'", (t.id,)).fetchall() == [("m_a",)]

def test_recipient_habit_only_for_that_recipient(conn, memory, recall, tasks, history):
    """认可了"给王总写信称呼用王总"（只对 wang@b.com）：给 li@c.com 写、或者不知道写给谁时都不能带。"""
    habit(conn, "m_w", "称呼用王总", recipient="wang@b.com")
    habit(conn, "m_all", "邮件结尾不写祝好")
    a = tasks.create(history.new_session("pending"), "回王总", "client"); profile(conn, a.id, category=None, recipient="Wang@B.com")
    b = tasks.create(history.new_session("pending"), "回李总", "client"); profile(conn, b.id, category=None, recipient="li@c.com")
    c = tasks.create(history.new_session("pending"), "写封信", "client"); profile(conn, c.id, category=None)
    assert "称呼用王总" in recall.layer1(Scope(a.id, "work")).text
    for t in (b, c):
        text = recall.layer1(Scope(t.id, "work")).text
        assert "称呼用王总" not in text and "不写祝好" in text

def test_habit_only_for_same_purpose_and_language(conn, memory, recall, tasks, history):
    """同一个收件人：催款信学到的语气不带进节日问候、也不带进英文催款信；"一律写中文"不分语言。"""
    habit(conn, "m_tone", "催款语气直接，写明期限", recipient="wang@b.com", purpose="chase", aspect="tone")
    habit(conn, "m_lang", "给王总一律写中文", recipient="wang@b.com", purpose="chase", aspect="language")
    texts = {}
    for name, purpose, language in (("催款", "chase", "zh"), ("问候", "greeting", "zh"), ("英文催款", "chase", "en")):
        t = tasks.create(history.new_session("pending"), name, "client")
        profile(conn, t.id, category=None, recipient="wang@b.com", purpose=purpose, language=language)
        texts[name] = recall.layer1(Scope(t.id, "work")).text
    assert "催款语气直接" in texts["催款"]
    assert "催款语气直接" not in texts["问候"] and "催款语气直接" not in texts["英文催款"]
    assert "一律写中文" in texts["催款"] and "一律写中文" in texts["英文催款"] and "一律写中文" not in texts["问候"]

def test_habits_stay_in_drawer(conn, memory, recall, tasks, history):
    t = tasks.create(history.new_session("pending"), "回审计", "client", drawer=Drawer.WORK)
    profile(conn, t.id)
    habit(conn, "m_p", "个人邮件的习惯", drawer="personal", category="审计")
    assert "个人邮件的习惯" not in recall.layer1(Scope(t.id, "work")).text

def test_no_profile_no_habits(conn, memory, recall):
    habit(conn, "m_a", "审计回复不写 We agree")
    assert "习惯" not in recall.layer1(Scope("t_none", "work")).text

async def test_skip_and_pause_commands(harness2_habits):
    h = harness2_habits
    task = await h.submit("【工作】回审计")
    profile(h.conn, task.id)
    habit(h.conn, "m_a", "审计回复不写 We agree", category="审计")
    h.recall.layer1(Scope(task.id, "work"))
    await h.say("参考了哪些", reply_to=None, task_id=task.id)
    await h.say("第1条这次不用", task_id=task.id)
    assert "审计回复不写 We agree" not in h.recall.layer1(Scope(task.id, "work")).text
    await h.say("停用第1条", task_id=task.id)
    assert h.conn.execute("SELECT paused FROM habits WHERE record_id='m_a'").fetchone()[0] == 1

def test_skip_carries_to_followups_but_not_to_new_tasks(conn, memory, recall, tasks, history):
    """在 A 里说"这次不用"：接着做的 B、再接着的 C 都不带；另起的新任务照常带。"""
    from megent.tasks.store import Origin
    app = HabitApplier(conn, memory)
    recall.habits = app
    habit(conn, "m_a", "审计回复不写 We agree", category="审计")
    a = tasks.create(history.new_session("pending"), "回审计", "client", drawer=Drawer.WORK)
    profile(conn, a.id)
    app.skip(a.id, "m_a")
    b = tasks.create(history.new_session("pending"), "回审计·接着", "client", drawer=Drawer.WORK,
                     origin=Origin.FOLLOWUP, follows_task=a.id)
    profile(conn, b.id)
    c = tasks.create(history.new_session("pending"), "回审计·再接着", "client", origin=Origin.FOLLOWUP, follows_task=b.id)
    profile(conn, c.id)
    other = tasks.create(history.new_session("pending"), "另一封审计回复", "client"); profile(conn, other.id)
    for t in (a, b, c):
        assert "审计回复不写 We agree" not in recall.layer1(Scope(t.id, "work")).text
    assert "审计回复不写 We agree" in recall.layer1(Scope(other.id, "work")).text

def test_skip_on_finished_task_reaches_running_followup(conn, memory, recall, tasks, history):
    """B 已经带着这条习惯在跑，你对着 A 的清单说"这次不用"：B 下一步之前收到说明。"""
    from megent.tasks.store import Origin, TaskState as S
    app = HabitApplier(conn, memory)
    recall.habits = app
    habit(conn, "m_a", "审计回复不写 We agree", category="审计")
    a = tasks.create(history.new_session("pending"), "回审计", "client", drawer=Drawer.WORK)
    profile(conn, a.id)
    tasks.transition(a.id, S.RUNNING, "s"); tasks.transition(a.id, S.DONE, "x")
    b = tasks.create(history.new_session("pending"), "回审计·接着", "client", drawer=Drawer.WORK,
                     origin=Origin.FOLLOWUP, follows_task=a.id)
    profile(conn, b.id)
    tasks.transition(b.id, S.RUNNING, "s")
    lease = tasks.issue_lease(b.id)
    assert "审计回复不写 We agree" in recall.layer1(Scope(b.id, "work")).text
    app.skip(a.id, "m_a")
    add = app.step_hook(lease, tasks.config(b.id))
    assert add is not None and "审计回复不写 We agree" in add.notes[0]

def test_skip_while_running_reaches_next_model_request(conn, memory, recall, tasks, history):
    """不中断任务时说"这次不用"：下一次模型请求前，agent 收到一条说明。"""
    from megent.history.store import EntryKind as K
    from megent.tasks.store import TaskState as S
    app = HabitApplier(conn, memory)
    recall.habits = app
    t = tasks.create(history.new_session("pending"), "回审计", "client", drawer=Drawer.WORK)
    profile(conn, t.id)
    habit(conn, "m_a", "审计回复不写 We agree", category="审计")
    tasks.transition(t.id, S.RUNNING, "s")
    lease = tasks.issue_lease(t.id)
    assert "审计回复不写 We agree" in recall.layer1(Scope(t.id, "work")).text   # 开工时进了系统提示
    assert app.step_hook(lease, tasks.config(t.id)) is None
    app.skip(t.id, "m_a")
    add = app.step_hook(lease, tasks.config(t.id))
    assert len(add.notes) == 1 and "审计回复不写 We agree" in add.notes[0] and "这次不用这条习惯" in add.notes[0]
    assert history.path_to_root(t.session_id)[-1].kind is K.SYSTEM_NOTE
    assert app.step_hook(lease, tasks.config(t.id)) is None                     # 只说一次

async def test_learning_switch_and_clear(harness2_habits, settings):
    h = harness2_habits
    await h.say("暂停学习习惯")
    assert settings.get("habits.learning")["paused"] is True
    habit(h.conn, "m_a", "审计回复不写 We agree")
    await h.say("清空全部习惯")
    card = [c for c in h.cards.open_cards() if c.kind == "habits_clear"][0]
    await h.cards.answer(card.id, "clear", "client")
    assert h.conn.execute("SELECT count(*) FROM habits").fetchone()[0] == 0

async def test_clear_voids_open_habit_cards_and_next_line_is_new_work(harness2_habits, memory, history, settings):
    from megent.habits.cards import HabitCards
    from tests.fakes import FakeBg
    h = harness2_habits
    for i in range(3):
        h.conn.execute("INSERT INTO habit_observations (drawer, task_type, recipient, aspect, observed, source, source_ref,"
                       " support_only, template_version, created_at) VALUES ('work','email','wang@b.com','wording',"
                       " '不写 We agree','mail_diff',?,0,'habit-observe-2','x')", (f"r{i}",))
    hc = HabitCards(h.conn, memory, history, h.cards, FakeBg([{"consistent": True, "practice": "给审计的回复不写 We agree",
                    "context": "审计回复", "counter_examples": 0, "suggested_category": "审计"}]), settings)
    await hc.run_once()
    await h.cards.answer([c for c in h.cards.open_cards() if c.kind == "habit"][0].id, "edit", "client")
    edit = [c for c in h.cards.open_cards() if c.kind == "habit_edit"][0]
    await h.say("清空全部习惯")
    await h.cards.answer([c for c in h.cards.open_cards() if c.kind == "habits_clear"][0].id, "clear", "client")
    assert not [c for c in h.cards.open_cards() if c.kind in ("habit", "habit_edit", "habit_revise")]
    assert h.cards.get(edit.id).status.value == "void"                 # 旧卡不能再答
    n = h.conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
    await h.say("帮我写周报")                                           # 没有进行中的任务、没有能打字回答的卡 → 新活
    assert h.conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == n + 1
    assert h.conn.execute("SELECT count(*) FROM habits").fetchone()[0] == 0
    assert h.conn.execute("SELECT count(*) FROM memory_records WHERE type='habit' AND status='active'").fetchone()[0] == 0


@pytest.fixture
def harness2_habits(conn, memory, history, materials, home, tasks, settings):
    from time import time
    from uuid import uuid4

    from megent.cards import CardService
    from megent.control.commands import HarnessCommands
    from megent.control.intake import InboundMessage, Intake
    from megent.control.router import MessageRouter
    from megent.harness.inbox import Inbox
    from megent.harness.lists import NumberedLists
    from megent.harness.route import TaskRouter
    from megent.memory.asklist import AskList
    from megent.memory.forget import ForgetList, Forgetter
    from megent.memory.forget_stage2 import stage2_drops
    from megent.memory.worker import Summaries
    from megent.outbox import Notifier
    from tests.fakes import FakeBg

    async def push(method, params):
        pass

    async def stop_all(via, request_id=None):
        pass

    def wake():
        pass

    settings.set("prompts.task_version", "stage2-1")
    notifier = Notifier(conn, lambda: [], push)
    cards = CardService(conn, notifier, push)
    inbox = Inbox(conn, tasks, history, notifier, home, wake=wake)
    task_router = TaskRouter(conn, tasks, history, cards, FakeBg(), notifier)
    forgetter = Forgetter(conn, memory, history, materials, home, ForgetList(home.forget_list_file), AskList(conn))
    forgetter.entry_drops, forgetter.any_drops, forgetter.record_drops = stage2_drops(conn, home)
    stub = SimpleNamespace(active=lambda: False, session_id=lambda: None, has_open_draft=lambda: False)
    router = MessageRouter(conn, settings=settings, notifier=notifier, cards=cards, history=history,
                           tasks=tasks, copyme=stub, review=stub, noted=stub, forgetter=forgetter,
                           summaries=Summaries(conn), profile=stub, memory=memory, push=push)
    commands = HarnessCommands(conn, tasks=tasks, history=history, notifier=notifier, cards=cards,
                               inbox=inbox, task_router=task_router, forgetter=forgetter)
    recall = Recall(conn, memory, HistorySearch(conn), None, history)
    recall.habits = HabitApplier(conn, memory, history)
    commands.recall, commands.lists, commands.memory = recall, NumberedLists(conn), memory
    router.add_commands(commands)
    intake = Intake(conn, home, tasks, history, stop_all, wake, push=push, router=router,
                    task_router=task_router, inbox=inbox)

    async def say(text, reply_to=None, task_id=None, new=False):
        return await intake.handle(InboundMessage("client", uuid4().hex, text, time(), [], reply_to,
                                                  page_task=task_id, force_new=new))

    async def submit(text):
        result = await say(text, new=True)
        return tasks.get(result.task_id)

    return SimpleNamespace(conn=conn, cards=cards, recall=recall, say=say, submit=submit)


async def test_my_profile_has_its_own_habit_section(conn, home, memory, materials):
    import docx

    from megent.cards import CardService
    from megent.distill.draft import DraftWriter
    from megent.memory.sketch import Sketch
    from megent.outbox import Notifier
    from tests.fakes import FakeBg

    async def push(method, params):
        pass

    habit(conn, "m_a", "审计回复不写 We agree", category="审计")
    bg = FakeBg()
    notifier = Notifier(conn, lambda: [], push)
    cards = CardService(conn, notifier, push)
    writer = DraftWriter(conn, home, memory, materials, Sketch(conn, memory, bg), bg, notifier, cards)
    draft_id = await writer.write("profile")

    paragraphs = [p.text for p in docx.Document(writer._last_path).paragraphs]
    mentions = [index for index, text in enumerate(paragraphs) if "审计回复不写 We agree" in text]
    assert len(mentions) == 1 and mentions[0] > paragraphs.index("我的习惯")
    assert "依据 3 次" in paragraphs[mentions[0]]
    row = conn.execute("SELECT record_id FROM draft_items WHERE draft_id=?", (draft_id,)).fetchone()
    assert row == ("m_a",)
