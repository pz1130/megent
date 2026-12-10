"""工具网关：agent 的每次工具调用都经这里（设计第 7.5 节）。

顺序：查租约（停步检查）→ ① 在 tool_calls 里占一个编号（'running'，立刻提交）→ ② 查工具开没开、校验参数、
执行（服务端工具交给 ServiceTools，别的在任务容器里）——这时没有任何事务开着 → ③ 再查租约：被停了、
被取消了就删掉占的编号、什么都不记 → ④ 一个中间没有 await 的事务里：记结果、记历史、补 entry_id、
调处理器的 commit → ⑤ 提交以后 announce、调处理器的 after → 脱敏、截断后交回。

规矩：任何时候都不跨 await 持有事务。控制服务的所有协程共用一条连接，transaction 遇到 conn.in_transaction
会直接并进去：跨 await 开着事务，别的协程这期间的写入会被并进来，出错时一起回滚。
定档审批、预算、账本在阶段 2、3 接进同一个 invoke；快照（Task 17）在 ② 里、工具真正执行之前拍。
Bash 交给 Jobs.run_bash（Task 18）：跑过 BACKGROUND_AFTER_S 秒还没完就转成后台作业，这次记 pending。
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Awaitable, Callable
from weakref import WeakValueDictionary

import jsonschema
from agentscope.message import Base64Source, DataBlock, TextBlock, ToolResultState
from agentscope.tool import ToolChunk

from megent.harness.calls import StepGate, ToolCallLog
from megent.harness.jobs import JOB_KEY, job_key_for
from megent.harness.snapshots import MUTATING_TOOLS
from megent.harness.turns import is_harness2
from megent.history.store import TOOL_RESULT_MAX_CHARS, EntryKind, HistoryStore
from megent.db import transaction
from megent.i18n import t
from megent.logs import log_event
from megent.paths import Paths
from megent.hostrun.backend import HostTaskSandbox, SandboxUnavailable
from megent.tasks.store import Lease, TaskConfig, TaskStore
from megent.tools.registry import MEMORY_SEARCH_TOOLS, TOOL_GROUPS, ToolRegistry
from megent.tools.service_tools import SERVICE_NAMES, ToolResult

if TYPE_CHECKING:
    from megent.harness.jobs import Jobs
    from megent.harness.snapshots import FileSnapshots
    from megent.harness.stuck import StuckWatch

log = logging.getLogger("megent.tools.gateway")

# 交回 agent 的整个响应最多这么多（文字的 UTF-8 字节 + 数据块 base64 的长度），远在本机接口一行 16 MiB 以内
TOOL_RESPONSE_MAX_BYTES = 12 * 1024 * 1024


def _too_large_note(size: int) -> str:
    # 这句是给模型看的工具结果，不是界面文字（和 HostRead 里的 PDF 提示一样不进翻译文件）
    return f"结果太大（约 {size / 1048576:.1f} MiB），没有交回；请换一种方式，例如按页读、先缩小"


def _block_size(block: DataBlock) -> int:
    src = block.source
    return len(src.data) if isinstance(src, Base64Source) else len(str(getattr(src, "url", "")))


async def _final_chunk(result) -> ToolChunk:
    """工具可能直接返回一个块，也可能返回异步生成器：取最后一个 is_last=True 的块，没有就取最后一个。"""
    if not inspect.isasyncgen(result) and not hasattr(result, "__aiter__"):
        return result
    last = last_final = None
    async for c in result:
        last = c
        if c.is_last:
            last_final = c
    chunk = last_final or last
    if chunk is None:
        raise RuntimeError("tool produced no result")
    return chunk


def _snapshot(root) -> dict[str, tuple[int, int]]:
    """工作目录里普通文件的 (大小, 修改时间纳秒)；跳过符号链接和 .megent/，不读内容。"""
    out: dict[str, tuple[int, int]] = {}
    root = str(root)
    for dirpath, dirs, files in os.walk(root, followlinks=False):
        if dirpath == root and ".megent" in dirs:
            dirs.remove(".megent")
        for name in files:
            p = os.path.join(dirpath, name)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            out[os.path.relpath(p, root)] = (st.st_size, st.st_mtime_ns)
    return out


def _snapshot_task(task_id: str) -> dict[str, tuple[int, int]]:
    """找到任务的工作目录再拍快照。会碰文件系统（建目录、os.walk），放在线程里跑，不堵事件循环。"""
    return _snapshot(Paths.from_env().task_dirs(task_id).work)


@dataclass
class _Ran:
    text: str
    state: ToolResultState
    outcome: str
    blocks: list[DataBlock] = field(default_factory=list)
    exit_code: int | None = None
    commit: Callable[[], list[int]] | None = None
    after: Callable[[], Awaitable[None]] | None = None
    discard: Callable[[], None] | None = None
    run_in_txn: Callable[[], ToolResult] | None = None
    on_blocks_delivered: Callable[[], None] | None = None
    blocks_omitted_text: str | None = None


def _drop(task_id: str, tool_name: str, ran: _Ran | None) -> None:
    """commit 没成：叫处理器收拾它在事务外做下的东西。出错只记日志，不盖住原来的异常。"""
    if ran is None or ran.discard is None:
        return
    try:
        ran.discard()
    except Exception as e:
        log_event(log, "tool.discard_failed", task_id=task_id, tool=tool_name, error_type=type(e).__name__)


def _refused(text: str, outcome: str) -> _Ran:
    return _Ran(text, ToolResultState.ERROR, outcome)


class ToolGateway:
    def __init__(self, tasks: TaskStore, history: HistoryStore, registry: ToolRegistry,
                 sandbox_for: Callable[[str], HostTaskSandbox | None], service=None,
                 calls: ToolCallLog | None = None, gate: StepGate | None = None, notifier=None,
                 plan_done: Callable[[str], int | None] = lambda tid: None,
                 stuck: StuckWatch | None = None, snapshots: FileSnapshots | None = None,
                 jobs: Jobs | None = None) -> None:
        self._tasks = tasks
        self._history = history
        self._registry = registry
        self._sandbox_for = sandbox_for
        self._service = service           # ServiceTools：服务端工具（不经沙箱）
        self._calls = calls
        self._gate = gate
        self._notifier = notifier         # Notifier：处理器 commit 里入队的消息，提交后由它 announce
        self._plan_done = plan_done
        self._stuck = stuck
        self._snapshots = snapshots       # FileSnapshots：改文件的工具执行之前拍一份（Task 17）；None 时不拍
        self._jobs = jobs                 # Jobs：长命令转后台（Task 18）；None 时 Bash 照旧等到跑完
        self._tool_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def _before_execute(self, task_id: str, tool_name: str, record_id: int | None) -> None:
        """改文件的工具真正执行之前拍一份。拍不成只记日志、照常执行：撤回恢复的是开始那一份，这一份只是中间记录。"""
        if self._snapshots is None or tool_name not in MUTATING_TOOLS:
            return
        try:
            self._snapshots.take(task_id, "before_tool", record_id)
        except Exception as e:
            log_event(log, "snapshot.take_failed", task_id=task_id, tool=tool_name, error_type=type(e).__name__)

    def _service_names(self) -> frozenset[str]:
        return self._service.names() if self._service is not None else frozenset(SERVICE_NAMES)

    async def _run(self, lease: Lease, cfg: TaskConfig, tool_name: str, args: dict,
                   record_id: int | None, call_id: str = "") -> _Ran:
        if cfg.memory_search == "off" and tool_name in MEMORY_SEARCH_TOOLS:
            return _refused(t("tool.not_open", name=tool_name), "not_open")
        groups = [g for g in cfg.open_groups if g in TOOL_GROUPS]     # 不认识的组名当没开
        if tool_name not in {n for g in groups for n in TOOL_GROUPS[g]}:
            return _refused(t("tool.not_open", name=tool_name), "not_open")
        spec = next((s for s in self._registry.specs(groups) if s.name == tool_name), None)
        if spec is None:
            return _refused(t("tool.not_open", name=tool_name), "not_open")
        try:
            jsonschema.validate(args, spec.input_schema)
        except jsonschema.ValidationError as e:
            where = "/".join(map(str, e.absolute_path)) or "(root)"
            # Note 的校验错误也入历史，不能把失败的正文和主题放进错误里。
            detail = e.validator if tool_name == "Note" else e.message
            return _refused(t("tool.bad_args", detail=f"{where}: {detail}"), "bad_args")
        if tool_name in self._service_names():
            if self._service is None:                 # 没接上服务端工具：当没开，绝不进容器
                return _refused(t("tool.not_open", name=tool_name), "not_open")
            self._before_execute(lease.task_id, tool_name, record_id)
            out = await self._service.invoke(lease, cfg, tool_name, args, record_id)
            outcome = out.outcome or ("error" if out.state == ToolResultState.ERROR else "ok")
            return _Ran(out.text, out.state, outcome, blocks=out.blocks, exit_code=out.exit_code,
                        commit=out.commit, after=out.after, discard=out.discard, run_in_txn=out.run_in_txn,
                        on_blocks_delivered=out.on_blocks_delivered, blocks_omitted_text=out.blocks_omitted_text)
        sandbox = self._sandbox_for(lease.task_id)
        if sandbox is None:                           # 没有容器就不执行，绝不换别的方式跑（第 9.2 节）
            return _refused(t("tool.sandbox_unavailable"), "error")
        self._before_execute(lease.task_id, tool_name, record_id)
        try:
            tool = self._registry.make(tool_name, sandbox.backend)

            async def execute() -> ToolChunk:
                return await _final_chunk(await tool(**args))

            if tool_name == "Bash" and self._jobs is not None:
                # 标上作业键，主机进程登记表按它区分和停掉这组进程
                token = JOB_KEY.set(job_key_for(call_id))
                try:
                    chunk, job_id = await self._jobs.run_bash(lease.task_id, lease.generation, record_id,
                                                              call_id, execute)
                finally:
                    JOB_KEY.reset(token)
                if job_id is not None:
                    # 给 agent 看的工具结果，不进翻译文件
                    return _Ran(f"命令还在跑，已转到后台作业 {job_id}。用 JobStatus、JobWait、JobStop 查看、等待或停止。",
                                ToolResultState.SUCCESS, "pending")
            else:
                chunk = await execute()
        except SandboxUnavailable:
            return _refused(t("tool.sandbox_unavailable"), "error")
        except Exception as e:                        # 取消（CancelledError）不在这里，照常往外抛
            return _refused(f"{type(e).__name__}: {e}", "error")
        texts = [b.text for b in chunk.content if isinstance(b, TextBlock)]
        blocks = [b for b in chunk.content if isinstance(b, DataBlock)]
        text = "".join(texts)
        for b in blocks:
            text += ("\n" if text else "") + f"[数据块：{b.source.media_type}]"
        state = ToolResultState(chunk.state)
        code = (chunk.metadata or {}).get("exit_code")
        return _Ran(text, state, "error" if state == ToolResultState.ERROR else "ok", blocks,
                    code if isinstance(code, int) and not isinstance(code, bool) else None)

    async def invoke(self, lease: Lease, cfg: TaskConfig, reply_key: str, tool_name: str,
                     call_id: str, args: dict) -> ToolChunk:
        if self._gate is not None and is_harness2(cfg.prompt_version):
            # A parallel tool must see the previous call's final outcome before checking the cap.
            lock = self._tool_locks.setdefault(lease.task_id, asyncio.Lock())
            async with lock:
                return await self._invoke(lease, cfg, reply_key, tool_name, call_id, args)
        return await self._invoke(lease, cfg, reply_key, tool_name, call_id, args)

    async def _invoke(self, lease: Lease, cfg: TaskConfig, reply_key: str, tool_name: str,
                      call_id: str, args: dict) -> ToolChunk:
        if self._gate is not None:                    # 旧代次抛 StaleLease；暂停、等回答抛 Parked；都什么都不记
            await self._gate.check(lease)
        else:
            self._tasks.validate(lease)
        # ① 先占编号（自己一个小事务、立刻提交）：处理器执行当中就要用它
        record_id = (self._calls.reserve(lease.task_id, lease.generation, call_id, tool_name, args)
                     if self._calls is not None else None)
        ran: _Ran | None = None
        try:
            before = await asyncio.to_thread(_snapshot_task, lease.task_id) if record_id is not None else {}
            # ② 执行：这时没有任何事务开着
            ran = await self._run(lease, cfg, tool_name, args, record_id, call_id)
            after = await asyncio.to_thread(_snapshot_task, lease.task_id) if record_id is not None else {}
            # ③ 执行期间被"停"了：结果作废，什么都不记。从这里到提交之间不再 await
            self._tasks.validate(lease)
        except BaseException:                         # StaleLease、取消（关服务）、处理器出错：都删掉占的编号
            if record_id is not None:
                self._calls.discard(record_id)
            _drop(lease.task_id, tool_name, ran)
            raise

        changed = sorted(p for p, v in after.items() if before.get(p) != v)
        produced = any(p not in before for p in after)
        # ④ 一个中间没有 await 的事务：结果、历史、entry_id、处理器的 commit 一起提交
        try:
            with transaction(self._tasks.conn):
                text, state, blocks, outcome = ran.text, ran.state, ran.blocks, ran.outcome
                metadata = {}
                if ran.run_in_txn is not None:
                    result = ran.run_in_txn()
                    text, state = result.text, result.state
                    if result.note_ids:
                        metadata["note_ids"] = result.note_ids
                    outcome = "error" if state == ToolResultState.ERROR else "ok"
                shown = self._history.redactor.redact(text).text
                if len(shown) > TOOL_RESULT_MAX_CHARS:
                    shown = shown[:TOOL_RESULT_MAX_CHARS] + "\n" + t(
                        "tool.truncated", shown=TOOL_RESULT_MAX_CHARS, total=len(text))
                size = len(shown.encode()) + sum(_block_size(b) for b in blocks)
                if size > TOOL_RESPONSE_MAX_BYTES:
                    blocks = []
                    if ran.blocks_omitted_text is not None:
                        # An input may already have completed even though its image is too large.
                        text = ran.blocks_omitted_text
                        shown = self._history.redactor.redact(text).text
                    else:
                        note = _too_large_note(size)
                        text += ("\n" if text else "") + note
                        shown += ("\n" if shown else "") + note
                        state, outcome = ToolResultState.ERROR, "error"
                if record_id is not None:
                    text, shown = f"#{record_id} {text}", f"#{record_id} {shown}"
                entry = self._history.append(
                    cfg.session_id, EntryKind.TOOL_RESULT,
                    {"name": tool_name, "output": text,
                     "state": "error" if state == ToolResultState.ERROR else "success", **metadata},
                    role="tool", as_msg_id=reply_key, as_block_id=call_id)
                oids = ran.commit() if ran.commit is not None else []
                if record_id is not None:
                    self._calls.finish(record_id, outcome, ran.exit_code, changed, produced, entry,
                                       plan_done=self._plan_done(lease.task_id))
        except BaseException:
            if record_id is not None:
                self._calls.discard(record_id)
            _drop(lease.task_id, tool_name, ran)
            raise
        # ⑤ 提交后先检查卡住，再发布已经提交的消息。
        if record_id is not None and self._stuck is not None:
            await self._stuck.after_call(lease, cfg, record_id)
        for oid in oids or []:
            if self._notifier is not None:
                await self._notifier.announce(oid)
        if ran.after is not None:
            try:
                await ran.after()
            except Exception as e:                    # 结果已经记下了；after 出错只记日志（取消照常往外抛）
                log_event(log, "tool.after_failed", task_id=lease.task_id, tool=tool_name,
                          error_type=type(e).__name__)
        if blocks and ran.on_blocks_delivered is not None:
            ran.on_blocks_delivered()
        return ToolChunk(content=[TextBlock(text=shown), *blocks], state=state, is_last=True)
