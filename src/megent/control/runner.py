"""任务执行（第 7.2、7.4 节）。两个名额加一个留给你的名额由 LaneScheduler 管；重启后接着做见 harness/resume.py。"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from megent.agent_runner.__main__ import EXIT_OK, EXIT_PARKED
from megent.control.agent_api import AgentApi
from megent.control.supervisor import AgentHandle, Supervisor
from megent.db import transaction
from megent.history.rebuild import rebuild, split_incoming
from megent.harness.limits import RUN_HEARTBEAT_S
from megent.harness.snapshots import FileSnapshots
from megent.harness.scheduler import Lane
from megent.harness.turns import Parked, is_harness2
from megent.history.store import EntryKind, HistoryStore
from megent.i18n import t
from megent.logs import log_event
from megent.models.catalog import Slot, load_providers, slot_choice
from megent.models.gateway import format_error_detail
from megent.outbox import Notifier, OutgoingKind
from megent.paths import Paths
from megent.secrets.redact import Redactor
from megent.memory.recall import Layer1, Recall, Scope, scope_for
from megent.prompts import builtin, compose_system_prompt
from megent.hostrun.backend import HostTaskSandbox, SandboxUnavailable, confirm_within
from megent.tasks.store import TERMINAL, Lease, StaleLease, Task, TaskState, TaskStore
from megent.tools.registry import MEMORY_SEARCH_TOOLS
from megent.wire import lease_to_dict, msg_to_dict

if TYPE_CHECKING:
    from megent.eval.lookup_watch import LookupWatch
    from megent.habits.profile import TaskProfiler
    from megent.harness.install import Installer

log = logging.getLogger("megent.runner")

_PARK_REASONS = {TaskState.QUEUED: "restart", TaskState.WAITING_ANSWER: "parked_question",
                 TaskState.PAUSED: "paused"}
LATE_AFTER_S = 1800
DEFAULT_CONTEXT_SIZE = 100000


def compose_reply(final: str, late_note: str | None, drawer_note: str | None) -> str:
    """拼最终回复：迟到提示在最前，正文居中，抽屉说明在最后。"""
    parts = [p for p in (late_note, final, drawer_note) if p]
    return "\n".join(parts)

DEFAULT_FORMATTER = "openai"
WAIT_POLL_S = 1.0
EXIT_AFTER_KILL_S = 2.0


class TaskRunner:
    def __init__(self, paths: Paths, tasks: TaskStore, history: HistoryStore, settings, supervisor: Supervisor,
                 sandbox_factory: Callable[[str, int, Path], HostTaskSandbox], registry, notifier: Notifier,
                 agent_api: AgentApi, clock: Callable[[], float] = time.time,
                 sandbox_stop_timeout_s: float = 20.0, recall: Recall | None = None, inbox=None,
                 snapshots: FileSnapshots | None = None, jobs=None, installer: Installer | None = None,
                 profiler: TaskProfiler | None = None, lookup: LookupWatch | None = None):
        self._paths, self._tasks, self._history, self._settings = paths, tasks, history, settings
        self._supervisor, self._sandbox_factory, self._registry = supervisor, sandbox_factory, registry
        self._notifier, self._api, self._clock = notifier, agent_api, clock
        self.sandbox_stop_timeout_s = sandbox_stop_timeout_s
        self._recall = recall     # None：第 ① 层为空（阶段 0 的构造方式照旧能用）
        self.inbox = inbox        # harness.inbox.Inbox；None：收尾时不管没读的插话（Task 39 接上）
        self._snapshots = snapshots   # FileSnapshots；None：不拍开始前的快照（Task 39 接上）
        self._jobs = jobs             # harness.jobs.Jobs；None：没有后台作业要停（Task 39 接上）
        self._installer = installer
        self.profiler = profiler
        self.lookup = lookup
        self.handles: dict[str, AgentHandle] = {}
        self.sandboxes: dict[str, HostTaskSandbox] = {}
        self.on_terminal: Callable[[str], Awaitable[None]] | None = None
        self.on_unconfirmed: Callable[[str, AgentHandle | None, HostTaskSandbox | None], None] = \
            lambda task_id, handle, sb: None
        self._running: dict[str, asyncio.Event] = {}

    # ---- 给别人用的 ----

    def sandbox_for(self, task_id: str) -> HostTaskSandbox | None:
        return self.sandboxes.get(task_id)

    async def wait_finished(self, task_id: str, timeout_s: float) -> bool:
        ev = self._running.get(task_id)
        if ev is None:
            return True
        try:
            await asyncio.wait_for(ev.wait(), timeout_s)
            return True
        except TimeoutError:
            return False

    async def fail_after_error(self, task_id: str, exc: BaseException) -> bool:
        try:
            if self._tasks.get(task_id).state in TERMINAL:
                return False
            detail = format_error_detail(exc)
            reason = f"{t('task.reason.internal_error')}\n{detail}" if detail else t("task.reason.internal_error")
            with transaction(self._tasks.conn):
                self._tasks.invalidate(task_id)
                self._tasks.transition(task_id, TaskState.FAILED, f"internal_error:{type(exc).__name__}")
                oid = self._notifier.enqueue(task_id, OutgoingKind.TEXT, {
                    "text_key": "task.failed", "params": {"reason": reason}})
        except Exception as e:
            log_event(log, "runner.fail_record_error", task_id=task_id, error_type=type(e).__name__)
            return False
        self._check_lookup(task_id)
        await self._notifier.announce(oid)
        return True

    def _agent_stderr_tail(self, task_id: str) -> str | None:
        path = self._paths.logs / f"agent-{task_id}.log"
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if not lines:
            return None
        tail = Redactor().redact(lines[-1]).text
        return tail[:300] + "…" if len(tail) > 300 else tail

    # ---- 跑一个任务 ----

    async def _stop_sandbox(self, task_id: str, sb: HostTaskSandbox) -> None:
        ok = await confirm_within(sb.stop(), self.sandbox_stop_timeout_s, "sandbox.stop")
        self.sandboxes.pop(task_id, None)
        if not ok:
            log_event(log, "sandbox.stop_unconfirmed", task_id=task_id)
            self.on_unconfirmed(task_id, None, sb)

    async def _wait_agent(self, task_id: str, lease: Lease, handle: AgentHandle) -> int | None:
        """不会无限等：每秒查一次租约；被"停"了就杀进程，杀不掉就交给持续清理的一方，返回 None。"""
        w = asyncio.ensure_future(self._supervisor.wait(handle))
        try:
            while True:
                try:
                    self._tasks.validate(lease)
                except StaleLease:
                    ok = await confirm_within(self._supervisor.kill(handle), self.sandbox_stop_timeout_s,
                                              "agent.kill")
                    if ok:
                        done, _ = await asyncio.wait({w}, timeout=EXIT_AFTER_KILL_S)
                        if w in done:
                            return w.result()
                    self.handles.pop(task_id, None)
                    self.on_unconfirmed(task_id, handle, None)
                    return None
                done, _ = await asyncio.wait({w}, timeout=WAIT_POLL_S)
                if w in done:
                    return w.result()
        finally:
            if not w.done():
                w.cancel()

    def _bootstrap(self, task_id: str, lease: Lease) -> dict:
        cfg = self._tasks.config(task_id)
        rebuilt = rebuild(self._history, cfg.session_id, workdir=self._paths.task_dirs(task_id).work)
        context, incoming = split_incoming(rebuilt.context)
        context_size, formatter = DEFAULT_CONTEXT_SIZE, DEFAULT_FORMATTER
        choice = slot_choice(self._settings, Slot(cfg.slot))
        provider = load_providers(self._settings).get(choice.provider_id) if choice is not None else None
        if provider is not None:
            context_size, formatter = provider.context_size, str(provider.kind)
        layer1 = Layer1("", (), "")
        if cfg.prompt_version != "stage0-1" and self._recall is not None:
            layer1 = self._recall.layer1(
                scope_for(self._tasks.conn, task_id, cfg.drawer.value, cfg.project, cfg.persona_id),
                cfg.prompt_version,
            )
        persona = None
        try:
            from megent.personas import PersonaStore
            persona = PersonaStore(self._tasks.conn).get(cfg.persona_id)
        except Exception:
            persona = None
        system_prompt = compose_system_prompt(cfg.prompt_version, drawer=cfg.drawer.value, project=cfg.project,
                                              lang=self._settings.get("ui.language"),
                                              layer1=layer1, lookup_first=self._settings.get("prompts.lookup_first"),
                                              persona=persona, mode=cfg.mode)
        specs = self._registry.specs(cfg.open_groups)
        if cfg.memory_search == "off":
            specs = [s for s in specs if s.name not in MEMORY_SEARCH_TOOLS]
        return {
            "lease": lease_to_dict(lease),
            "system_prompt": system_prompt,
            "summary": rebuilt.summary,
            "context": [msg_to_dict(m) for m in context],
            "incoming": msg_to_dict(incoming) if incoming is not None else None,
            "tools": [s.to_dict() for s in specs],
            "context_size": context_size,
            "formatter": formatter,
            "agent_socket": str(self._paths.agent_socket),
        }

    def _push_layer2(self, task_id: str) -> None:
        """在 _bootstrap 之前：SYSTEM_NOTE 进了对话历史，重建出来的上下文里就有它（第一次模型调用就看得到）。"""
        if self._recall is None:
            return
        cfg = self._tasks.config(task_id)
        if not is_harness2(cfg.prompt_version) or self._recall.layer2_done(task_id):
            return
        first = next((e for e in self._history.path_to_root(cfg.session_id)
                      if e.kind is EntryKind.USER_MESSAGE), None)
        text, files = "", []
        if first is not None and not first.deleted:
            text, files = first.content.get("text") or "", list(first.content.get("files") or [])
        conn = self._tasks.conn
        extra_note = builtin.NOTE_MEMORY_SEARCH_OFF if cfg.memory_search == "off" else None
        with transaction(conn):            # 里面都是同步的，没有 await
            l2 = self._recall.layer2(
                scope_for(conn, task_id, cfg.drawer.value, cfg.project, cfg.persona_id), text, files,
                force=(cfg.memory_search == "on"), extra_note=extra_note,
            )
            if l2.text:
                self._history.append(cfg.session_id, EntryKind.SYSTEM_NOTE, l2.note_content(), role="system")
        log_event(log, "runner.layer2", task_id=task_id, records=len(l2.record_ids), notes=len(l2.note_ids),
                  materials=len(l2.material_ids), history=len(l2.history_ids), pushed=bool(l2.text))

    def _late_note(self, task: Task) -> str | None:
        if task.inbound_sent_at is None:
            return None
        created = datetime.fromisoformat(task.created_at).timestamp()
        if created - task.inbound_sent_at <= LATE_AFTER_S:
            return None
        sent = datetime.fromtimestamp(task.inbound_sent_at)
        today = datetime.fromtimestamp(self._clock()).date()
        stamp = sent.strftime("%H:%M") if sent.date() == today else sent.strftime("%m-%d %H:%M")
        return t("reply.late_note", sent_at=stamp)

    async def _heartbeat(self, run_id: int) -> None:
        while True:
            await asyncio.sleep(RUN_HEARTBEAT_S)
            try:
                self._tasks.touch_run(run_id)
            except Exception as e:
                log_event(log, "runner.heartbeat_error", error_type=type(e).__name__)

    def _check_launch(self, lease: Lease) -> None:
        self._tasks.validate(lease)
        if parked := _PARK_REASONS.get(self._tasks.get(lease.task_id).state):
            raise Parked(parked)

    async def run_one(self, task: Task, lane: Lane = "work") -> TaskState:
        current = self._tasks.get(task.id).state
        if current is not TaskState.QUEUED:
            return current
        finished = asyncio.Event()
        self._running[task.id] = finished
        sb: HostTaskSandbox | None = None
        run_id: int | None = None
        beat: asyncio.Task | None = None
        end_reason = "failed"       # 抛出异常或被取消时的默认理由；各出口改成自己的（附录 H）
        try:
            # 1. 开始，拿租约，记这一次运行
            self._tasks.transition(task.id, TaskState.RUNNING, "start")
            lease = self._tasks.issue_lease(task.id)
            run_id = self._tasks.start_run(task.id, lease.generation, lane)
            beat = asyncio.create_task(self._heartbeat(run_id))
            # 1b. 起容器之前：还没有"开始之前"那一份就拍（附件已经在里面）。按有没有 start 判断，不按运行记录：
            #     写了运行记录、还没拍就崩溃的，下次运行补拍——那时容器还没起过，工作目录还是开始前的样子
            if self._snapshots is not None and not self._snapshots.has_start(task.id):
                self._snapshots.take(task.id, "start")
            if self.profiler is not None and is_harness2(task.prompt_version):
                await self.profiler.ensure(task)
                self._check_launch(lease)
            # 1c. 第 ② 层：开工时推一次相关记忆。同样每次运行都看 layer2_done，不按运行记录判断；
            #     记账、recall_log、SYSTEM_NOTE 一个事务提交，中途崩溃就都没有，下次运行重做
            self._push_layer2(task.id)
            # 2. 起容器：先放进 sandboxes，启动途中"停"也找得到它
            sb = self._sandbox_factory(task.id, lease.generation, self._paths.task_dirs(task.id).work)
            self.sandboxes[task.id] = sb
            try:
                await sb.start()
            except SandboxUnavailable:
                self.sandboxes.pop(task.id, None)
                sb = None
                log_event(log, "sandbox.unavailable", task_id=task.id)
            # 3. 再查一次租约：启动途中被"停"了就不起 agent，不发任何消息
            self._check_launch(lease)
            if sb is not None and self._installer is not None and is_harness2(task.prompt_version):
                _installed, failures = await self._installer.reapply(task.id, sb)
                self._check_launch(lease)
                if failures:
                    self._history.append(task.session_id, EntryKind.SYSTEM_NOTE,
                                         {"text": "（系统说明）" + "；".join(failures)}, role="system")
            # 4–6. 起 agent，等它结束
            bootstrap = self._bootstrap(task.id, lease)
            handle = await self._supervisor.spawn(task.id, bootstrap)
            self.handles[task.id] = handle
            code = await self._wait_agent(task.id, lease, handle)
            self.handles.pop(task.id, None)
            # 7. 停容器
            if sb is not None:
                stopping, sb = sb, None
                await self._stop_sandbox(task.id, stopping)
            # 8. 被"停"了：不发任何消息
            current = self._tasks.get(task.id)
            if current.state is TaskState.CANCELLED:
                end_reason = "stopped"
                return current.state
            # 8b. 用"交付"交付了：交付消息已经发过，不再发
            if current.state is TaskState.DONE and current.delivered_at is not None:
                end_reason = "delivered"
                return current.state
            # 8c. 已经由别人判成没做完（例如没交付就想结束、提醒过也不交付）：消息已经发过，不再发
            if current.state is TaskState.FAILED:
                end_reason = "failed"
                return current.state
            # 8a. 控制服务让它停的（排队、等回答、暂停）：不发任何消息，只记理由
            parked = _PARK_REASONS.get(current.state)
            if parked is not None:
                self._tasks.invalidate(task.id)
                end_reason = parked
                return current.state
            final = self._tasks.final_text(task.id)
            conn = self._tasks.conn
            # 9. 做完了：转 DONE 和回复一起提交
            if code == EXIT_OK and final:
                note = self._late_note(current)
                drawer_note = (t("drawer.assumed", drawer=t(f"drawer.{current.drawer}"))
                               if current.drawer_basis == "default_noted" else None)
                reply = compose_reply(final, note, drawer_note)
                with transaction(conn):
                    self._tasks.transition(task.id, TaskState.DONE, "done")
                    oid = self._notifier.enqueue(task.id, OutgoingKind.TEXT, {"text": reply})
                end_reason = "legacy_done"
                await self._notifier.announce(oid)
                return TaskState.DONE
            # 10. 没做完（RUNNING 而退出码是 EXIT_PARKED：本不该发生，照内部错误记）
            if code == EXIT_PARKED:
                await self.fail_after_error(task.id, RuntimeError("parked_exit_but_running"))
                end_reason = "failed"
                return self._tasks.get(task.id).state
            failure_info = self._api.failure_reason(task.id)
            if failure_info is not None:
                text_key, params = failure_info
            else:
                tail = self._agent_stderr_tail(task.id)
                fallback = f"agent_exit_{code}: {tail}" if tail else f"agent_exit_{code}"
                text_key, params = ("health.model_failing", {"reason": fallback})
            with transaction(conn):
                self._tasks.transition(task.id, TaskState.FAILED, f"agent_exit_{code}")
                oid = self._notifier.enqueue(task.id, OutgoingKind.TEXT, {
                    "text_key": "task.failed", "params": {"reason": t(text_key, **params)}})
            end_reason = "failed"
            await self._notifier.announce(oid)
            return TaskState.FAILED
        except StaleLease:
            end_reason = "stopped"
            return self._tasks.get(task.id).state
        except Parked as exc:
            self._tasks.invalidate(task.id)
            end_reason = exc.reason
            return self._tasks.get(task.id).state
        except asyncio.CancelledError:
            # 控制服务在关闭：没有别的理由时记 restart；已经停在等回答/暂停的，用它们自己的理由
            if end_reason == "failed":
                try:
                    end_reason = _PARK_REASONS.get(self._tasks.get(task.id).state, "restart")
                except Exception:
                    end_reason = "restart"
            raise
        finally:
            if beat is not None:
                beat.cancel()
                await asyncio.gather(beat, return_exceptions=True)
            # 收尾顺序定死：先停后台作业、再停容器并等 agent 进程退出，最后才 end_run——
            # tasks.has_open_run 为假时，就不会再有任何东西往工作目录里写（撤回靠这一点，Task 17）
            if self._jobs is not None:
                try:
                    self._jobs.stop_all_for(task.id)
                except Exception as e:      # 记不上也不能挡住下面停容器
                    log_event(log, "runner.jobs_stop_error", task_id=task.id, error_type=type(e).__name__)
            handle = self.handles.pop(task.id, None)
            if handle is not None and not await confirm_within(
                    self._supervisor.kill(handle), self.sandbox_stop_timeout_s, "agent.kill"):
                self.on_unconfirmed(task.id, handle, None)
            if sb is not None:
                await self._stop_sandbox(task.id, sb)
            self.sandboxes.pop(task.id, None)
            if run_id is not None:
                try:
                    self._tasks.end_run(run_id, end_reason)
                except Exception as e:      # 记不上也不能挡住下面的收尾信号
                    log_event(log, "runner.end_run_error", task_id=task.id, error_type=type(e).__name__)
            try:
                if self.on_terminal and self._tasks.get(task.id).state in TERMINAL:
                    await self.on_terminal(task.id)
            except Exception as exc:
                log_event(log, "runner.terminal_cleanup_error", task_id=task.id, error_type=type(exc).__name__)
            try:
                await self._inbox_after(task.id)
            except Exception as e:          # 收件箱出错也不能挡住下面的收尾信号；没读的话留给启动时补漏
                log_event(log, "runner.inbox_error", task_id=task.id, error_type=type(e).__name__)
            finally:
                self._check_lookup(task.id)
                self._running.pop(task.id, None)
                finished.set()

    def _check_lookup(self, task_id: str) -> None:
        if self.lookup is not None:
            try:
                if self._tasks.get(task_id).state in (TaskState.DONE, TaskState.FAILED):
                    self.lookup.check()
            except Exception as exc:
                log_event(log, "runner.lookup_error", task_id=task_id, error_type=type(exc).__name__)

    async def _inbox_after(self, task_id: str) -> None:
        """任务结束时还没读的插话：做完 / 没做完的开接着做的新任务，被停掉的放下。"""
        if self.inbox is None:
            return
        state = self._tasks.get(task_id).state
        if state in (TaskState.DONE, TaskState.FAILED):
            await self.inbox.on_task_finished(task_id)
        elif state is TaskState.CANCELLED:
            self.inbox.on_task_cancelled(task_id)
