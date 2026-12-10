import pytest
from agentscope.message import Base64Source, DataBlock, ToolResultState

from megent.computer.shots import image_block
from megent.tasks.store import TaskState
from megent.tools.gateway import TOOL_RESPONSE_MAX_BYTES, ToolGateway
from megent.tools.registry import TOOL_GROUPS
from megent.tools.service_tools import ServiceTools, ToolOutcome
from tests.computer.fakes import png_of
from tests.fakes import FakeRegistry


@pytest.mark.parametrize("oversized", [False, True])
async def test_service_tool_blocks_under_existing_response_rules(tasks, history, monkeypatch, oversized):
    task = tasks.create(history.new_session("t"), "x", "client")
    tasks.transition(task.id, TaskState.RUNNING, "start")
    lease, cfg = tasks.issue_lease(task.id), tasks.config(task.id)
    monkeypatch.setitem(TOOL_GROUPS, "computer", ["ComputerScreenshot"])
    cfg.open_groups.append("computer")
    service = ServiceTools(None)
    gateway = ToolGateway(tasks, history, FakeRegistry(), lambda task_id: None, service=service)
    image = image_block(png_of(10, 10))
    if oversized:
        image = DataBlock(source=Base64Source(data="A" * (TOOL_RESPONSE_MAX_BYTES + 1), media_type="image/png"))

    async def screenshot(*args):
        return ToolOutcome("[截图 10×10]", blocks=[image])

    service.register("ComputerScreenshot", screenshot)
    chunk = await gateway.invoke(lease, cfg, "r1", "ComputerScreenshot", "c1", {})
    entry = history.path_to_root(cfg.session_id)[-1]
    if oversized:
        assert chunk.state is ToolResultState.ERROR
        assert "结果太大" in entry.content["output"]
        assert len(chunk.content) == 1
    else:
        assert chunk.state is ToolResultState.SUCCESS and chunk.content[1] == image
        assert entry.content == {"name": "ComputerScreenshot", "output": "[截图 10×10]", "state": "success"}
