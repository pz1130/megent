import pytest
from megent.harness.turns import Parked, StepAdd, TurnControl
from megent.rpc.protocol import PARKED, RpcError
from megent.tasks.store import TaskState as S

@pytest.fixture
def running(tasks, history):
    t = tasks.create(history.new_session("pending"), "x", "client")
    tasks.transition(t.id, S.RUNNING, "start")
    return t, tasks.issue_lease(t.id)

async def test_default_before_reasoning_is_empty(tasks, history, running):
    tc = TurnControl(tasks, history)
    assert await tc.before_reasoning(running[1]) == {"inputs": [], "notes": []}

async def test_hooks_merge_in_order_and_parked_becomes_rpc_error(tasks, history, running):
    tc = TurnControl(tasks, history)
    tc.add_step_hook(lambda lease, cfg: StepAdd(inputs=[{"entry_id": 1, "text": "a", "files": []}], notes=[]))
    tc.add_step_hook(lambda lease, cfg: StepAdd(inputs=[], notes=["n"]))
    assert await tc.before_reasoning(running[1]) == {"inputs": [{"entry_id": 1, "text": "a", "files": []}],
                                                     "notes": ["n"]}
    def park(lease, cfg):
        raise Parked("paused")
    tc.add_step_hook(park)
    with pytest.raises(RpcError) as e:
        await tc.before_reasoning(running[1])
    assert e.value.code == PARKED

async def test_reply_ended_legacy_saves_final_text(tasks, history, running):
    tc = TurnControl(tasks, history)
    assert await tc.reply_ended(running[1], "做完了") == {"action": "exit"}
    assert tasks.final_text(running[0].id) == "做完了"

async def test_first_end_hook_with_an_answer_wins(tasks, history, running):
    tc = TurnControl(tasks, history)
    tc.add_end_hook(lambda lease, cfg, text: None)
    tc.add_end_hook(lambda lease, cfg, text: {"action": "again", "inputs": [], "notes": ["x"]})
    tc.add_end_hook(lambda lease, cfg, text: {"action": "exit"})
    assert (await tc.reply_ended(running[1], "t"))["action"] == "again"
