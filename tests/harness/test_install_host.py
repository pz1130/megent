import pytest
from agentscope.message import ToolResultState
from agentscope.tool._builtin._backend import ExecResult
from megent.harness.install import Installer
from megent.harness.plan import PlanStore
from megent.tasks.store import TaskState as S


class FakeBackend:
    def __init__(self, codes=None):
        self.calls, self.codes, self.workdir = [], codes or {}, "/w"

    async def exec_shell(self, command, *, cwd=None, timeout=None, stdin=None):
        del cwd, timeout, stdin
        self.calls.append(command)
        return ExecResult(self.codes.get(command[0].rsplit("/", 1)[-1], 0), b"", b"")


class FakeSandbox:
    def __init__(self, b):
        self.backend, self.stopped = b, False


@pytest.fixture
def plans(conn):
    return PlanStore(conn)


@pytest.fixture
def lease_cfg(history, tasks):
    t = tasks.create(history.new_session("pending"), "转表格", "client", prompt_version="stage2-1")
    tasks.transition(t.id, S.RUNNING, "s")
    return tasks.issue_lease(t.id), tasks.config(t.id)


@pytest.fixture
def inst(conn, home, plans, redactor, lease_cfg):
    lease, cfg = lease_cfg
    plans.save(lease.task_id, [{"text": "装工具", "done": False}, {"text": "用工具", "done": False}])
    b = FakeBackend()
    return Installer(conn, home, plans, lambda tid: FakeSandbox(b), redactor=redactor), b, lease, cfg, home


async def test_pypi_makes_venv_once_then_installs_wheels_only(inst):
    i, b, lease, cfg, home = inst
    out = await i.tool(lease, cfg, {"source": "pypi", "packages": ["requests==2.32.3"], "reason": "抓网页", "plan_step": 1}, 1)
    assert out.state == ToolResultState.SUCCESS and "venv/bin" in out.text
    tools = str(home.task_dirs(lease.task_id).tools)
    assert b.calls[0] == ["python3", "-m", "venv", f"{tools}/venv"]
    assert b.calls[1][:4] == [f"{tools}/venv/bin/pip", "install", "--only-binary", ":all:"]
    assert b.calls[1][-1] == "requests==2.32.3"


async def test_npm_ignores_scripts(inst):
    i, b, lease, cfg, home = inst
    del home
    await i.tool(lease, cfg, {"source": "npm", "packages": ["marked@12.0.0"], "reason": "转 markdown", "plan_step": 1}, 1)
    assert "--ignore-scripts" in b.calls[-1] and b.calls[-1][0] == "npm"


async def test_apt_is_gone(inst):
    i, b, lease, cfg, home = inst
    del home
    out = await i.tool(lease, cfg, {"source": "apt", "packages": ["jq"], "reason": "x", "plan_step": 1}, 1)
    assert out.state == ToolResultState.ERROR and b.calls == []


async def test_missing_runtime_explained(inst):
    i, b, lease, cfg, home = inst
    del home
    b.codes["npm"] = 127
    out = await i.tool(lease, cfg, {"source": "npm", "packages": ["marked@12.0.0"], "reason": "x", "plan_step": 1}, 1)
    assert out.state == ToolResultState.ERROR and "本机没有 npm" in out.text


async def test_reapply_is_a_no_op(inst):
    i, b, lease, cfg, home = inst
    del cfg, home
    assert await i.reapply(lease.task_id, FakeSandbox(b)) == (0, [])
