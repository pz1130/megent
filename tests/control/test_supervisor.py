# tests/control/test_supervisor.py
import asyncio, json, os, time
import pytest
from megent.control.supervisor import Supervisor, AgentAuthorizer, hello_handler, AGENT_ENV_KEYS
from megent.rpc.peer import PeerInfo
from megent.rpc.server import Principal, RpcServer
from megent.rpc.protocol import RpcError
from megent.agent_runner.__main__ import EXIT_LOST_CONTROL

# macOS 的 CoreFoundation 在每个进程启动时自己加上它（env -i 也一样），值是文本编码的编号，不是我们传的
OS_INJECTED = {"__CF_USER_TEXT_ENCODING"}

def alive(pid):
    try:
        os.kill(pid, 0); return True
    except ProcessLookupError:
        return False

async def read_json_line(handle):
    return json.loads(await asyncio.wait_for(handle.process.stdout.readline(), 10))

async def test_runner_env_has_no_secrets(home, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-leak-1234567890")
    sup = Supervisor(home)
    h = await sup.spawn("t_env", {}, extra_args=["--selftest-env"])
    out = await read_json_line(h); await sup.wait(h)
    assert set(out["env"]) - OS_INJECTED <= set(AGENT_ENV_KEYS)
    assert "sk-ant-should-not-leak" not in json.dumps(out)
    assert out["cwd"] == str(home.task_dirs("t_env").agent_cwd)
    assert out["cwd_files"] == ["tmp"]

async def test_kill_ends_process_group_within_2s(home):
    sup = Supervisor(home)
    h = await sup.spawn("t_kill", {}, extra_args=["--selftest-sleep"])
    gpid = (await read_json_line(h))["grandchild_pid"]
    t0 = time.monotonic(); assert await sup.kill(h) is True
    assert time.monotonic() - t0 < 2.5
    await asyncio.sleep(0.2)
    assert not alive(h.pid) and not alive(gpid)
    assert h.pid not in sup.live_pids()

async def test_kill_twice_is_quiet(home):
    sup = Supervisor(home)
    h = await sup.spawn("t_k2", {}, extra_args=["--selftest-sleep"]); await read_json_line(h)
    assert await sup.kill(h) is True and await sup.kill(h) is True

async def test_authorizer_only_live_children(home):
    sup = Supervisor(home); auth = AgentAuthorizer(sup)
    assert await auth.authorize(PeerInfo(pid=os.getpid(), audit_token=b"\0" * 32)) is None
    h = await sup.spawn("t_auth", {}, extra_args=["--selftest-sleep"]); await read_json_line(h)
    p = await auth.authorize(PeerInfo(pid=h.pid, audit_token=b"\0" * 32))
    assert p.kind == "agent_pending"
    await sup.kill(h)

async def test_hello_upgrades_only_with_right_token(home):
    sup = Supervisor(home)
    h = await sup.spawn("t_hello", {}, extra_args=["--selftest-sleep"]); await read_json_line(h)
    p = Principal(kind="agent_pending", pid=h.pid)
    with pytest.raises(RpcError):
        await hello_handler(sup, p, {"hello_token": "wrong"})
    assert p.kind == "agent_pending"
    assert await hello_handler(sup, p, {"hello_token": h.hello_token}) == {"task_id": "t_hello"}
    assert p.kind == "agent" and p.task_id == "t_hello"
    await sup.kill(h)

async def test_spawn_does_not_touch_lease(home):
    sup = Supervisor(home)
    bs = {"lease": {"task_id": "t_l", "generation": 3, "token": "lease-tok"}}
    h = await sup.spawn("t_l", bs, extra_args=["--selftest-sleep"]); await read_json_line(h)
    assert bs == {"lease": {"task_id": "t_l", "generation": 3, "token": "lease-tok"}}   # 调用方的字典没被改
    assert h.hello_token != "lease-tok"
    await sup.kill(h)

async def test_runner_exits_when_control_socket_closes(home):
    sup = Supervisor(home)
    async def hello(p, params):
        return await hello_handler(sup, p, params)
    async def hang(p, params):
        await asyncio.sleep(60)
    handlers = {"agent.hello": hello, "model.call": hang, "model.count_tokens": hang}
    srv = RpcServer(home.agent_socket, handlers, AgentAuthorizer(sup),
                    {"agent_pending": frozenset({"agent.hello"}), "agent": frozenset(handlers)})
    await srv.start()
    bs = {"lease": {"task_id": "t_lost", "generation": 1, "token": "lease-tok"}, "agent_socket": str(home.agent_socket),
          "system_prompt": "x", "summary": "", "context": [],
          "incoming": {"name": "user", "role": "user", "content": [{"type": "text", "text": "hi"}]},
          "tools": [], "context_size": 100000, "formatter": "openai"}
    h = await sup.spawn("t_lost", bs)
    await asyncio.sleep(2.0)          # runner 已连上并卡在 model.call
    await srv.close()
    assert await asyncio.wait_for(sup.wait(h), 10) == EXIT_LOST_CONTROL


# ---- 审阅修正（第 1 轮） ----
import signal
from megent.control import supervisor as supmod
from megent.control.supervisor import AgentSpawnError

async def test_kill_returns_false_not_raise_when_group_probe_says_eperm(home, monkeypatch):
    # macOS：组里只剩没收走的僵尸时 killpg(pid, 0) 报 EPERM —— 不能确认没了，但也不能抛
    sup = Supervisor(home)
    h = await sup.spawn("t_eperm", {}, extra_args=["--selftest-sleep"]); await read_json_line(h)
    real_killpg = os.killpg
    def fake_killpg(pgid, sig):
        if sig == 0:
            raise PermissionError(1, "Operation not permitted")
        return real_killpg(pgid, sig)
    monkeypatch.setattr(supmod.os, "killpg", fake_killpg)
    assert supmod._group_gone(h.pid) is False
    assert await sup.kill(h, grace_s=0.2) is False
    monkeypatch.setattr(supmod.os, "killpg", real_killpg)
    assert await sup.kill(h) is True

async def test_spawn_gives_up_when_child_never_reads_bootstrap(home, monkeypatch):
    monkeypatch.setattr(supmod, "BOOTSTRAP_WRITE_TIMEOUT_S", 1.0)
    sup = Supervisor(home)
    t0 = time.monotonic()
    with pytest.raises(AgentSpawnError):
        # --selftest-sleep 从不读标准输入；1 MB 的启动包远超管道缓冲区
        await sup.spawn("t_stuck", {"big": "x" * (1024 * 1024)}, extra_args=["--selftest-sleep"])
    assert time.monotonic() - t0 < 5
    assert sup.live_pids() == set()

async def test_kill_after_confirmed_gone_sends_no_signal(home, monkeypatch):
    sup = Supervisor(home)
    h = await sup.spawn("t_gone", {}, extra_args=["--selftest-env"]); await read_json_line(h)
    await sup.wait(h)
    assert await sup.kill(h) is True
    sent = []
    real_killpg = os.killpg
    def spy(pgid, sig):
        sent.append(sig); return real_killpg(pgid, sig)
    monkeypatch.setattr(supmod.os, "killpg", spy)
    assert await sup.kill(h) is True
    assert all(s == 0 for s in sent)            # 只探了一下，没发 SIGTERM/SIGKILL
