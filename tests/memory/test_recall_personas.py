import pytest

from megent.cards import CardService
from megent.drawers import Drawer
from megent.history.search import HistorySearch
from megent.history.store import EntryKind
from megent.memory.asklist import AskList
from megent.memory.index import IndexWorker
from megent.memory.recall import Recall, Scope
from megent.memory.relate import Relator
from megent.memory.sketch import Sketch
from megent.memory.store import Draft, RecordStatus, RecordType, SourceRef, SourceRole
from megent.memory.worker import RememberTool, Summaries
from megent.outbox import Notifier
from megent.personas import DEFAULT_PERSONA, PersonaStore
from megent.skills.scrub import Scrubber, known_names
from tests.fakes import FakeBg, FakeClock

WANG = "pe_0000000a"


@pytest.fixture
def recall_env(conn, memory, materials, history):
    worker = IndexWorker(conn)
    sketch = Sketch(conn, memory, FakeBg([]))
    rec = Recall(conn, memory, HistorySearch(conn), materials, history, sketch_text=sketch.text_for)
    return rec, memory, worker, conn


def _mk(memory, worker, draft_of, persona, content, *, block="projects", drawer="work", req="r"):
    res = memory.create(req, draft_of(content=content, block=block, drawer=drawer, persona_id=persona, terms=()))
    worker.run_once()
    return res.record_id


def test_other_persona_sees_nothing_of_mine_when_share_off(recall_env, draft_of):
    recall, memory, worker, _ = recall_env
    _mk(memory, worker, draft_of, DEFAULT_PERSONA, "项目A 的客户是星辰公司", block="projects", req="r1")
    out = recall.search_memory(Scope(None, "work", persona=WANG, share_work=False), ["星辰"])
    assert "星辰" not in out


def test_share_on_shows_only_three_blocks(recall_env, draft_of):
    recall, memory, worker, _ = recall_env
    _mk(memory, worker, draft_of, DEFAULT_PERSONA, "项目A 的客户是星辰公司", block="projects", req="r1")
    _mk(memory, worker, draft_of, DEFAULT_PERSONA, "星辰的邮件开头写您好", block="speaking", req="r2")
    out = recall.search_memory(Scope(None, "work", persona=WANG, share_work=True), ["星辰"])
    assert "项目A 的客户是星辰公司" in out and "（来自用户的资料）" in out
    assert "您好" not in out


def test_share_on_layer2_shows_only_three_blocks_and_layer1_stays_isolated(recall_env, draft_of):
    recall, memory, worker, _ = recall_env
    _mk(memory, worker, draft_of, DEFAULT_PERSONA, "项目A 的客户是星辰公司", block="projects", req="r1")
    _mk(memory, worker, draft_of, DEFAULT_PERSONA, "星辰邮件要分点", block="speaking", drawer="both", req="r2")
    l1 = recall.layer1(Scope(None, "work", persona=WANG, share_work=True))
    assert "星辰" not in l1.text
    l2 = recall.layer2(Scope(None, "work", persona=WANG, share_work=True), "给星辰公司发报价", [])
    assert "项目A 的客户是星辰公司" in l2.text and "（来自用户的资料）" in l2.text
    assert "分点" not in l2.text


async def test_share_on_still_writes_own_persona(conn, memory, materials, history, tasks):
    ps = PersonaStore(conn)
    wang = ps.create("小王")
    ps.update(wang.id, share_work=True)
    sid = history.new_session("t_rem")
    tasks.create(sid, "报价", "client", task_id="t_rem", drawer=Drawer.WORK, persona_id=wang.id)
    history.append(sid, EntryKind.USER_MESSAGE, {"text": "记住：给星辰的报价单要加盖公章"}, role="user", channel="client")
    lease = tasks.issue_lease("t_rem")
    cfg = tasks.config("t_rem")

    async def push(m, p):
        pass

    notifier = Notifier(conn, lambda: [], push, clock=FakeClock())
    cards = CardService(conn, notifier, push)
    recall = Recall(conn, memory, HistorySearch(conn), materials, history)
    relator = Relator(
        conn,
        memory,
        materials,
        FakeBg([]),
        AskList(conn),
        similar=lambda d, c, persona=DEFAULT_PERSONA: recall.memory_hits(d, [c], persona=persona),
    )
    tool = RememberTool(conn, history, memory, relator, notifier, cards, Summaries(conn))
    res = await tool(
        lease,
        cfg,
        {
            "content": "给星辰的报价单要加盖公章",
            "quote": "给星辰的报价单要加盖公章",
            "type": "fact",
            "block": "working",
        },
    )
    assert res.startswith("已记下：")
    assert memory.find(drawers=["personal", "work", "both"]) == []
    assert len(memory.find(drawers=["personal", "work", "both"], personas=[wang.id])) == 1


def test_me_scope_unchanged(recall_env, draft_of):
    recall, memory, worker, _ = recall_env
    _mk(memory, worker, draft_of, DEFAULT_PERSONA, "周报分点写", block="speaking", drawer="both", req="r1")
    a = recall.layer1(Scope(None, "work")).text
    b = recall.layer1(Scope(None, "work", persona=DEFAULT_PERSONA)).text
    assert a == b


def test_skill_scrub_removes_persona_names(conn, settings, redactor):
    ps = PersonaStore(conn)
    wang = ps.create("小王")
    ps.mark_deleted(wang.id)
    names = known_names(conn, settings, "work")
    assert "小王" in names.people
    res = Scrubber(redactor, names).scrub("SKILL.md", "这份邮件交给小王处理")
    assert "小王" not in res.text
