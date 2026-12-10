"""agent 子进程（Task 17，第 7.1、7.4 节）：启动包从标准输入读，模型和工具都经本机接口转给控制服务。"""
import asyncio
import contextlib
import json
import os
import subprocess
import sys
import time
import uuid

from agentscope.agent import Agent
from agentscope.state import AgentState
from agentscope.tool import Toolkit

from megent.agent_runner.proxies import (AllowAllPermissions, CallIdMiddleware, GatewayChatModel, GatewayTool,
                                         NoAutoCompaction, StepMiddleware, append_step)
from megent.rpc.client import RpcClient
from megent.rpc.protocol import PARKED, STALE_LEASE, RpcError
from megent.tools.registry import ToolSpec
from megent.wire import msg_from_dict

EXIT_OK = 0
EXIT_LOST_CONTROL = 3
EXIT_STALE = 4
EXIT_ERROR = 5
EXIT_PARKED = 6


async def _watch_control(rpc) -> None:
    """和控制服务的连接一断就立刻退出：没有控制服务，agent 不该再做任何事。"""
    await rpc.closed.wait()
    os._exit(EXIT_LOST_CONTROL)


async def run(bootstrap: dict, rpc_factory=RpcClient.connect) -> int:
    rpc = None
    watchdog = None
    try:
        rpc = await rpc_factory(bootstrap["agent_socket"])
        await rpc.call("agent.hello", {"hello_token": bootstrap["hello_token"]})
        lease = bootstrap["lease"]
        model = GatewayChatModel(rpc, lease, bootstrap["context_size"], bootstrap["formatter"])
        tools = [GatewayTool(rpc, lease, ToolSpec(**t)) for t in bootstrap["tools"]]
        agent = Agent(
            name="megent",
            system_prompt=bootstrap["system_prompt"],
            model=model,
            toolkit=Toolkit(tools=tools),
            # 这三个由 runner 固定装上，agent 和材料都改不了
            middlewares=[CallIdMiddleware(), StepMiddleware(rpc, lease), AllowAllPermissions(), NoAutoCompaction()],
            state=AgentState(summary=bootstrap["summary"],
                             context=[msg_from_dict(m) for m in bootstrap["context"]]),
        )
        reply_key = uuid.uuid4().hex
        model.reply_key = reply_key
        for t in tools:
            t.reply_key = reply_key
        watchdog = asyncio.create_task(_watch_control(rpc))
        inputs = msg_from_dict(bootstrap["incoming"]) if bootstrap["incoming"] else None
        while True:
            result = await agent.reply(inputs)
            r = await rpc.call("task.reply_ended", {"lease": lease, "reply_key": reply_key,
                                                    "final_text": result.get_text_content() or ""})
            if r["action"] != "again":
                return EXIT_OK
            append_step(agent, r["inputs"], r["notes"])
            inputs = None
    except RpcError as e:
        if e.code == PARKED:
            return EXIT_PARKED
        if e.code == STALE_LEASE:
            return EXIT_STALE
        _report(e)
        return EXIT_ERROR
    except ConnectionError:
        return EXIT_LOST_CONTROL
    except Exception as e:
        _report(e)
        return EXIT_ERROR
    finally:
        # 先停看门任务，再关连接：自己关连接不算失联
        if watchdog is not None:
            watchdog.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watchdog
        if rpc is not None:
            with contextlib.suppress(Exception):
                await rpc.close()


def _report(e: BaseException) -> None:
    from megent.models.gateway import format_error_detail
    print(format_error_detail(e), file=sys.stderr, flush=True)


def main() -> None:
    if "--selftest-env" in sys.argv:
        print(json.dumps({"env": dict(os.environ), "cwd": os.getcwd(), "cwd_files": sorted(os.listdir("."))}),
              flush=True)
        sys.exit(0)
    if "--selftest-sleep" in sys.argv:
        child = subprocess.Popen(["sleep", "600"])
        print(json.dumps({"grandchild_pid": child.pid}), flush=True)
        while True:
            time.sleep(3600)
    bootstrap = json.load(sys.stdin)
    sys.exit(asyncio.run(run(bootstrap)))


if __name__ == "__main__":
    main()
