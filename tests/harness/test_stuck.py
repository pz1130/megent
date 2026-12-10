# tests/harness/test_stuck.py
import json
import pytest

from tests.control.conftest import harness2, stack
from agentscope.message import TextBlock, ToolCallBlock, ToolResultState
from megent.harness.calls import CallRecord
from megent.harness.stuck import detect
from megent.tasks.store import TaskState as S
from tests.fakes import FakeTool

def rec(i, tool="Bash", h="h1", outcome="error", plan_done=None, produced=False):
    return CallRecord(id=i, task_id="t", generation=1, call_id=f"c{i}", tool=tool, args_hash=h, outcome=outcome,
                      exit_code=None, files_changed=[], produced=produced, entry_id=None, started_at="", ended_at="")

def test_detect_rules():
    assert detect([rec(i) for i in range(5, 0, -1)]) == "same_failure"
    assert detect([rec(i) for i in range(4, 0, -1)]) is None
    assert detect([rec(5, h="h2")] + [rec(i) for i in range(4, 0, -1)]) is None
    assert detect([rec(i, outcome="bad_args", h=f"h{i}") for i in range(5, 0, -1)]) == "bad_args"
    calm = [rec(i, outcome="ok", h=f"h{i}", plan_done=2) for i in range(30, 0, -1)]
    assert detect(calm) == "no_progress"
    assert detect(calm[:29]) is None
    calm[3] = rec(27, outcome="ok", h="x", plan_done=2, produced=True)
    assert detect(calm) is None

def test_detect_no_progress_ignores_job_wait_polls():
    # 20 pairs of Bash(pending) + JobWait(ok) = 40 records, but only 20 real actions (< 30)
    mixed = []
    for i in range(40, 0, -2):
        mixed.append(rec(i, tool="JobWait", outcome="ok", h=f"w{i}", plan_done=0))
        mixed.append(rec(i - 1, tool="Bash", outcome="pending", h=f"b{i}", plan_done=0))
    assert detect(mixed) is None
    # 5 consecutive identical JobWait errors still trigger same_failure
    assert detect([rec(i, tool="JobWait", outcome="error", h="w1") for i in range(5, 0, -1)]) == "same_failure"

def test_detect_no_progress_fast_needs_more_calls():
    calm = [rec(i, outcome="ok", h=f"h{i}") for i in range(45, 0, -1)]
    assert detect(calm[:30]) == "no_progress"
    assert detect(calm[:44], fast=True) is None
    assert detect(calm, fast=True) == "no_progress"
    assert detect([rec(i) for i in range(5, 0, -1)], fast=True) == "same_failure"

async def test_fifth_same_failure_stops_no_sixth(harness2_stuck):
    h = harness2_stuck
    h.registry.tool = FakeTool(text="命令出错", state=ToolResultState.ERROR)
    h.model.script = [("ok", [ToolCallBlock(id=f"c{i}", name="Bash", input='{"file_path": "x"}')]) for i in range(8)]
    task = await h.submit("跑一下脚本")
    state = await h.runner.run_one(task)
    assert state is S.WAITING_ANSWER
    assert len(h.registry.tool.calls) == 5
    card = h.ask.open_card(task.id)
    assert card.data["stuck"] is True
    assert h.conn.execute("SELECT origin FROM ask_items ORDER BY rowid DESC").fetchone()[0] == "stuck"
    assert h.conn.execute("SELECT end_reason FROM task_runs WHERE task_id=?", (task.id,)).fetchone()[0] == "parked_question"

async def test_counting_restarts_after_answer(harness2_stuck):
    h = harness2_stuck
    h.registry.tool = FakeTool(text="命令出错", state=ToolResultState.ERROR)
    h.model.script = [("ok", [ToolCallBlock(id=f"c{i}", name="Bash", input='{"file_path": "x"}')]) for i in range(5)]
    task = await h.submit("跑一下脚本")
    await h.runner.run_one(task)
    await h.cards.answer(h.ask.open_card(task.id).id, "continue", "client")
    h.model.script = [("ok", [ToolCallBlock(id="d1", name="Bash", input='{"file_path": "x"}')]),
                      ("ok", [ToolCallBlock(id="d2", name="Deliver", input=json.dumps({"not_done": [{"text": "脚本", "reason": "一直出错"}]}))])]
    assert await h.runner.run_one(h.tasks.get(task.id)) is S.DONE           # 回答以后第 1 次失败不会马上又算卡住


@pytest.fixture
async def harness2_stuck(harness2, conn, tasks):
    from megent.harness.stuck import StuckWatch
    from megent.memory.asklist import AskList
    h = harness2
    gw = h.api.tool_gw
    gw._plan_done = lambda tid: (p := h.plans.get(tid)) and p.done
    gw._stuck = StuckWatch(conn, tasks, h.calls, h.plans, h.cards, AskList(conn))
    yield h


@pytest.mark.parametrize("existing_question", [False, True])
async def test_gateway_parks_at_threshold_and_resets_after_answer(conn, tasks, history, existing_question):
    from megent.cards import CardService
    from megent.harness.ask import QUESTION_CARD, AskService
    from megent.harness.calls import ToolCallLog
    from megent.harness.limits import STUCK_SAME_FAILURES
    from megent.harness.plan import PlanStore
    from megent.harness.stuck import StuckWatch
    from megent.memory.asklist import AskList
    from megent.outbox import Notifier
    from megent.tasks.store import StaleLease
    from megent.tools.gateway import ToolGateway
    from tests.fakes import FakeRegistry, FakeSandbox

    async def push(method, params):
        pass

    notifier = Notifier(conn, lambda: [], push)
    cards, calls, plans = CardService(conn, notifier, push), ToolCallLog(conn), PlanStore(conn)
    ask = AskService(conn, tasks, history, cards, plans, wake=lambda: None)
    watch = StuckWatch(conn, tasks, calls, plans, cards, AskList(conn))
    tool = FakeTool(text="read failed", state=ToolResultState.ERROR)
    gateway = ToolGateway(tasks, history, FakeRegistry(tool), lambda _: FakeSandbox(), calls=calls, stuck=watch)
    task = tasks.create(history.new_session("pending"), "read a document", "client", prompt_version="stage2-1")
    tasks.transition(task.id, S.RUNNING, "start")
    lease, cfg = tasks.issue_lease(task.id), tasks.config(task.id)

    if existing_question:
        await cards.create(task.id, QUESTION_CARD, {"text": "Which document?"}, [],
                           data={"free_text": True, "question": "Which document?"})
    for i in range(STUCK_SAME_FAILURES):
        await gateway.invoke(lease, cfg, "reply", "Read", f"call-{i}", {"file_path": "sample.txt"})
    if existing_question:
        assert tasks.get(task.id).state is S.RUNNING
        assert not ask.open_card(task.id).data.get("stuck")
        assert len(cards.open_cards()) == 1
        assert tasks.get(task.id).stuck_after == 0
        return
    assert tasks.get(task.id).state is S.WAITING_ANSWER
    with pytest.raises(StaleLease):
        await gateway.invoke(lease, cfg, "reply", "Read", "blocked", {"file_path": "sample.txt"})
    assert len(tool.calls) == STUCK_SAME_FAILURES
    await cards.answer(ask.open_card(task.id).id, "pause", "client")
    assert tasks.get(task.id).state is S.PAUSED
    assert tasks.get(task.id).stuck_after == STUCK_SAME_FAILURES
