import asyncio
from types import SimpleNamespace

import pytest
from agentscope.tool._builtin._backend import ExecResult

from megent.agent_runner.__main__ import EXIT_OK
from megent.control.runner import TaskRunner
from megent.harness.install import Installer, validate
from megent.harness.plan import PlanStore
from megent.history.store import EntryKind
from megent.outbox import Notifier, render_text
from megent.secrets.redact import Redactor
from megent.tasks.store import TaskState as S
from tests.fakes import FakeRegistry, FakeTaskSandbox


@pytest.mark.parametrize(
    "source,bad",
    [
        ("pypi", "requests; rm -rf /"),
        ("pypi", "--index-url=http://evil"),
        ("apt", "jq"),
        ("npm", "../../etc"),
        ("github", "owner/repo@$(id)"),
        ("pypi", "pkg==1.0 extra"),
        ("npm", "-pkg"),
        ("npm", "@scope/name@--flag"),
        ("github", "owner/.."),
        ("github", "owner/repo@heads/../other"),
        ("github", "owner/repo@/head"),
        ("github", "owner/repo@head//branch"),
        ("github", "owner/repo@refs/./branch"),
    ],
)
def test_package_names_validated_against_injection(source, bad):
    with pytest.raises(ValueError):
        validate(source, [bad])


def test_valid_names():
    assert validate("pypi", [" tabulate==0.9.0 "]) == ["tabulate==0.9.0"]
    assert validate("npm", ["@scope/name@1.2.3"]) == ["@scope/name@1.2.3"]
    assert validate("github", ["owner/repo@v1.0"]) == ["owner/repo@v1.0"]
    with pytest.raises(ValueError):
        validate("pypi", [f"p{i}" for i in range(11)])


@pytest.fixture
def env(conn, home, tasks, history):
    plans = PlanStore(conn)
    sb_runs = []

    class B:
        async def exec_shell(self, command, cwd=None, timeout=None):
            del cwd, timeout
            sb_runs.append(command)
            return ExecResult(exit_code=0, stdout=b"", stderr=b"")

    class SB:
        backend = B()
        stopped = False

    inst = Installer(conn, home, plans, sandbox_for=lambda tid: SB())
    t = tasks.create(history.new_session("pending"), "转表格", "client", prompt_version="stage2-1")
    tasks.transition(t.id, S.RUNNING, "s")
    lease = tasks.issue_lease(t.id)
    plans.save(t.id, [{"text": "读数据", "done": True}, {"text": "转成表格", "done": False}])
    return inst, sb_runs, t, lease, tasks.config(t.id), conn, home


async def _invoke(inst, *args):
    out = await inst.tool(*args)
    if out.commit is not None:
        out.commit()
    return out


ARGS = {"source": "pypi", "packages": ["tabulate==0.9.0"], "reason": "把数据转成表格", "plan_step": 2}


async def test_plan_step_must_exist(env):
    inst, sb_runs, _, lease, cfg, _, _ = env
    out = await _invoke(inst, lease, cfg, {**ARGS, "plan_step": 9}, 1)
    assert "先用 Plan 列出计划" in out.text and sb_runs == []


async def test_secret_in_package_refused(env, monkeypatch):
    inst, sb_runs, _, lease, cfg, _, _ = env
    monkeypatch.setattr(inst, "_redactor", Redactor(lambda: ["secretpkg"]))
    out = await _invoke(inst, lease, cfg, {**ARGS, "packages": ["secretpkg"]}, 1)
    assert "不能包含密钥" in out.text and sb_runs == []


async def test_reapply_and_report_once(env):
    inst, sb_runs, t, lease, cfg, conn, _ = env
    out = await _invoke(inst, lease, cfg, ARGS, 1)
    assert "装好了" in out.text and len(sb_runs) == 2
    assert conn.execute("SELECT ok, cache_key FROM task_installs WHERE task_id=?", (t.id,)).fetchone() == (1, "")
    line = inst.report_line(t.id)
    assert render_text(line) == "装了：tabulate==0.9.0（pypi，为第 2 步：把数据转成表格）"
    assert inst.report_line(t.id) is None

    class SB2:
        stopped = False
        calls = []

    assert await inst.reapply(t.id, SB2()) == (0, []) and SB2.calls == []


async def test_github_install_message(env):
    inst, sb_runs, t, lease, cfg, _, home = env
    out = await _invoke(inst, lease, cfg, {**ARGS, "source": "github", "packages": ["org/repo@v1"]}, 1)
    tools = str(home.task_dirs(t.id).tools)
    assert "下载好了" in out.text and f"{tools}/src/" in out.text
    assert sb_runs[0][:2] == ["/bin/sh", "-c"]


def _failing_sandbox(code=1, err=b"pip: error: No space left on device"):
    class B:
        async def exec_shell(self, command, cwd=None, timeout=None):
            del command, cwd, timeout
            return ExecResult(exit_code=code, stdout=b"", stderr=err)

    return type("SB", (), {"backend": B(), "stopped": False})()


async def test_install_failure_is_not_success(env, monkeypatch):
    inst, _, t, lease, cfg, conn, _ = env
    monkeypatch.setattr(inst, "_sandbox_for", lambda tid: _failing_sandbox())
    out = await _invoke(inst, lease, cfg, ARGS, 1)
    assert "装好了" not in out.text and "没有装上" in out.text and "No space left" in out.text
    assert conn.execute("SELECT ok FROM task_installs WHERE task_id=?", (t.id,)).fetchone()[0] == 0
    assert await inst.reapply(t.id, _failing_sandbox()) == (0, [])


async def test_install_failure_redacts_before_truncating(env, monkeypatch):
    inst, _, task, lease, cfg, conn, _ = env
    secret = "some-secret-" + "x" * 210
    monkeypatch.setattr(inst, "_redactor", Redactor(lambda: [secret]))
    monkeypatch.setattr(inst, "_sandbox_for", lambda tid: _failing_sandbox(err=secret.encode()))
    out = await _invoke(inst, lease, cfg, ARGS, 1)
    (error,) = conn.execute("SELECT error FROM task_installs WHERE task_id=?", (task.id,)).fetchone()
    for text in (error, out.text):
        assert "[已脱敏:known]" in text and "xxxxxxxx" not in text


async def test_runner_reapplies_before_agent_bootstrap_and_reports_failure(
    conn, home, history, tasks, settings, monkeypatch
):
    beating = asyncio.Event()
    task = tasks.create(history.new_session("pending"), "恢复任务", "client", prompt_version="stage2-1")
    sandbox = FakeTaskSandbox(task.id, 1, home.task_dirs(task.id).work)

    async def heartbeat(run_id):
        del run_id
        beating.set()
        await asyncio.Event().wait()

    async def reapply(task_id, sb):
        assert task_id == task.id and sb is sandbox and sb.started
        await asyncio.wait_for(beating.wait(), 5)
        return 0, ["上次安装失败"]

    async def spawn(task_id, bootstrap):
        assert any("（系统说明）上次安装失败" in str(msg) for msg in bootstrap["context"])
        tasks.set_final_text(task_id, "完成")
        return object()

    async def wait(handle):
        del handle
        return EXIT_OK

    async def push(method, data):
        del method, data

    runner = TaskRunner(
        home,
        tasks,
        history,
        settings,
        SimpleNamespace(spawn=spawn, wait=wait),
        lambda *args: sandbox,
        FakeRegistry(),
        Notifier(conn, lambda: [], push),
        agent_api=None,
        installer=SimpleNamespace(reapply=reapply),
    )
    monkeypatch.setattr(runner, "_heartbeat", heartbeat)
    assert await runner.run_one(task) is S.DONE
    notes = [entry for entry in history.path_to_root(task.session_id) if entry.kind is EntryKind.SYSTEM_NOTE]
    assert len(notes) == 1 and notes[0].content["text"] == "（系统说明）上次安装失败"


async def test_fast_task_installs_without_plan(env, tasks, history):
    inst, sb_runs, _, _, _, conn, _ = env
    t = tasks.create(history.new_session("f"), "做表", "client", prompt_version="stage5-2", mode="fast")
    tasks.transition(t.id, S.RUNNING, "s")
    out = await _invoke(inst, tasks.issue_lease(t.id), tasks.config(t.id), {**ARGS, "plan_step": 1}, 1)
    assert "装好了" in out.text and sb_runs
    assert conn.execute("SELECT ok FROM task_installs WHERE task_id=?", (t.id,)).fetchone() == (1,)
