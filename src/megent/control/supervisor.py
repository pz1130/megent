"""agent 子进程的看管（第 7.1、7.9 节）：干净的环境起进程、按进程组杀、凭一次性口令认进程。"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import os
import secrets
import signal
import sys
from dataclasses import dataclass

from megent.paths import Paths
from megent.rpc.peer import PeerInfo
from megent.rpc.protocol import UNAUTHORIZED, RpcError
from megent.rpc.server import Principal

AGENT_ENV_KEYS = ("PATH", "HOME", "LANG", "PYTHONNOUSERSITE", "TMPDIR")

# agent.sock 上每类对端能调的方法：没打招呼之前只能 agent.hello
AGENT_ALLOWED: dict[str, frozenset[str]] = {
    "agent_pending": frozenset({"agent.hello"}),
    "agent": frozenset({"model.call", "model.count_tokens", "tool.invoke", "task.before_reasoning",
                        "task.reply_ended"}),
}

KILL_AFTER_SIGKILL_S = 1.0      # SIGKILL 之后最多再等 1 秒
BOOTSTRAP_WRITE_TIMEOUT_S = 10.0  # [我的判断] 启动包 10 秒内写不进去就算起不来：杀掉整组再报错
_POLL_S = 0.02


class AgentSpawnError(RuntimeError):
    """agent 进程起来了，但启动包没能在时限内交给它（进程组已经杀掉）。"""


@dataclass
class AgentHandle:
    pid: int
    task_id: str
    hello_token: str
    process: asyncio.subprocess.Process


def _group_gone(pgid: int) -> bool:
    """整个进程组（agent 和它起的子进程）都没了。"""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        # macOS：组里只剩还没被 launchd 收走的僵尸时报 EPERM。还不能确认没了，接着等
        return False
    return False


def _signal_group(pgid: int, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, sig)


class Supervisor:
    def __init__(self, paths: Paths, python: str = sys.executable):
        self.paths = paths
        self.python = python
        self._handles: dict[int, AgentHandle] = {}

    async def spawn(self, task_id: str, bootstrap: dict, extra_args: list[str] = ()) -> AgentHandle:
        agent_cwd = self.paths.task_dirs(task_id).agent_cwd
        tmp = agent_cwd / "tmp"
        tmp.mkdir(exist_ok=True)
        hello_token = secrets.token_urlsafe(32)
        # 新字典：不改调用方的启动包；lease 原样带过去（由 TaskRunner 放进来，附录 E）
        payload = {**bootstrap, "hello_token": hello_token}
        env = {"PATH": "/usr/bin:/bin", "HOME": str(agent_cwd), "LANG": "en_US.UTF-8",
               "PYTHONNOUSERSITE": "1", "TMPDIR": str(tmp)}
        self.paths.logs.mkdir(parents=True, exist_ok=True)
        with open(self.paths.logs / f"agent-{task_id}.log", "ab") as log_file:
            process = await asyncio.create_subprocess_exec(
                self.python, "-m", "megent.agent_runner", *extra_args,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=log_file,
                cwd=agent_cwd, env=env, start_new_session=True)
        handle = AgentHandle(pid=process.pid, task_id=task_id, hello_token=hello_token, process=process)
        self._handles[process.pid] = handle
        try:
            await asyncio.wait_for(self._send_bootstrap(process, payload), BOOTSTRAP_WRITE_TIMEOUT_S)
        except TimeoutError:
            # 子进程卡住不读：不能让 spawn 一直挂着（"停"那时还拿不到 handle）
            await self.kill(handle)
            raise AgentSpawnError(f"agent for {task_id} did not read its bootstrap within "
                                  f"{BOOTSTRAP_WRITE_TIMEOUT_S}s") from None
        return handle

    @staticmethod
    async def _send_bootstrap(process: asyncio.subprocess.Process, payload: dict) -> None:
        # 进程可能不读标准输入就退了（测试开关）：写不进去不算错
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            process.stdin.write(json.dumps(payload).encode("utf-8"))
            await process.stdin.drain()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            process.stdin.close()
            await process.stdin.wait_closed()

    async def kill(self, handle: AgentHandle, grace_s: float = 2.0) -> bool:
        """先 SIGTERM 整个进程组，等 grace_s 秒，还在就 SIGKILL，再最多等 1 秒。
        返回"确认已经没了"：进程已退出，且整个进程组都不在了。"""
        pgid = handle.pid
        if handle.process.returncode is not None and _group_gone(pgid):
            # 已经确认没了：不再发信号，免得进程号被复用后误杀别人的进程组
            return True
        _signal_group(pgid, signal.SIGTERM)
        if await self._wait_gone(handle, grace_s):
            return True
        _signal_group(pgid, signal.SIGKILL)
        return await self._wait_gone(handle, KILL_AFTER_SIGKILL_S)

    async def _wait_gone(self, handle: AgentHandle, timeout: float) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            if handle.process.returncode is not None and _group_gone(handle.pid):
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(_POLL_S)

    async def wait(self, handle: AgentHandle) -> int:
        return await handle.process.wait()

    def _prune(self) -> None:
        for pid in [p for p, h in self._handles.items() if h.process.returncode is not None]:
            del self._handles[pid]

    def live_pids(self) -> set[int]:
        self._prune()
        return set(self._handles)

    def token_for(self, pid: int) -> tuple[str, str] | None:
        self._prune()
        h = self._handles.get(pid)
        return None if h is None else (h.task_id, h.hello_token)


class AgentAuthorizer:
    """agent.sock 只认控制服务自己起的、还活着的 agent 进程；先给 agent_pending，打完招呼才升级。"""

    def __init__(self, supervisor: Supervisor):
        self.supervisor = supervisor

    async def authorize(self, peer: PeerInfo) -> Principal | None:
        if peer.pid in self.supervisor.live_pids():
            return Principal(kind="agent_pending", pid=peer.pid)
        return None


async def hello_handler(supervisor: Supervisor, principal: Principal, params: dict) -> dict:
    """凭 spawn 时发的一次性口令确认"就是我刚起的那个进程"。只认进程，不看租约（租约由之后每次调用自己带，Task 22）。"""
    found = supervisor.token_for(principal.pid)
    given = params.get("hello_token")
    if found is None or not isinstance(given, str):
        raise RpcError(UNAUTHORIZED, "unauthorized")
    task_id, token = found
    if not hmac.compare_digest(token.encode("utf-8"), given.encode("utf-8")):
        raise RpcError(UNAUTHORIZED, "unauthorized")
    principal.kind = "agent"
    principal.task_id = task_id
    return {"task_id": task_id}
