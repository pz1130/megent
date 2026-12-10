import pytest
from megent.drawers import Drawer
from megent.tasks.store import TaskState as S


@pytest.fixture
def running_task(tasks, history):
    t = tasks.create(
        history.new_session("pending"),
        "工作测试任务",
        "client",
        drawer=Drawer.WORK,
        prompt_version="stage2-2",
    )
    tasks.transition(t.id, S.RUNNING, "start")
    return tasks.issue_lease(t.id), tasks.config(t.id)
