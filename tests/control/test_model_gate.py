import pytest
from megent.harness.turns import Parked
from megent.tasks.store import TaskState as S

async def test_model_gateway_checks_gate_before_each_attempt(stack):
    from megent.harness.calls import StepGate
    stack.model_gw._gate = StepGate(stack.tasks)
    task = await stack.submit("hi")
    stack.tasks.transition(task.id, S.RUNNING, "start")
    lease = stack.tasks.issue_lease(task.id)
    stack.tasks.pause(task.id, "user", "user")
    from megent.models.catalog import Slot
    with pytest.raises(Parked):
        await stack.model_gw.call(lease, Slot.WORK, task.session_id, "r", "stage1-1", [], None, None)
    assert stack.model.calls == []
