"""控制服务总装（第 2.3、7.9、9.2 节）：单实例锁、启动顺序、收尾顺序。"""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import logging
import os
import secrets
import shutil
import signal
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from megent.aio import SpawnScope, spawn
from megent.backup import Snapshots, finish_quarantine
from megent.cards import CardOption, CardService, is_still_valid, on_sent_recorder
from megent.connectors.admin import ConnectorAdmin
from megent.connectors.oauth import OAuthFlows
from megent.connectors.paste import PasteBook
from megent.net.fetch import SafeFetch
from megent.skills.export import SkillExporter, file_text_from
from megent.skills.forget import SkillDraftGuard
from megent.skills.hint import SkillHints, used_line_for
from megent.skills.importer import SkillImporter
from megent.skills.doctools import DocTools
from megent.skills.presets import sync_presets
from megent.skills.store import SkillStore
from megent.skills.tools import SkillTools
from megent.channels.keeper import ChannelKeeper
from megent.connectors.cards import ConnectorCards
from megent.connectors.host import ConnectorHost
from megent.connectors.install import Installer as ConnectorInstaller
from megent.connectors.registry import Registry as ConnectorRegistry
from megent.connectors.store import ConnectorStore
from megent.connectors.tools import ConnectorExecutor, ConnectorTools
from megent.harness.turns import TurnControl, use_prompt_book
from megent.harness.calls import StepGate, ToolCallLog
from megent.control.agent_api import AGENT_ALLOWED, AGENT_CANCEL_ON_DISCONNECT, AgentApi
from megent.control.client_api import CLIENT_ALLOWED, ClientApi
from megent.control.commands import HarnessCommands
from megent.control.health import HealthView
from megent.control.intake import Intake
from megent.control.ledger_view import LedgerView
from megent.control.recovery import Recovery
from megent.control.router import MessageRouter
from megent.copyme.session import CopyMe
from megent.distill.draft import DraftWriter
from megent.distill.parse import ParseFailed, Parsed, make_parse_runner
from megent.distill.pipeline import ImportPipeline
from megent.distill.review import ReviewService
from megent.exam.holdout import ExamBank
from megent.exam.run import ExamRunner
from megent.exam.sent_swap import SentSwap
from megent.eval.bg_bench import BgBench
from megent.eval.lookup_watch import LookupWatch
from megent.eval.model_switch import ModelSwitch
from megent.eval.rollout import Rollouts
from megent.files.writeback import FileWriteExecutor, WritebackContext, prepare_write
from megent.prompts.book import PromptBook, install
from megent.habits.apply import HabitApplier
from megent.habits.cards import HabitCards
from megent.habits.observe import HabitObserver
from megent.habits.profile import TaskProfiler
from megent.harness.actions import ActionLedger
from megent.harness.approvals import ApprovalStore
from megent.harness.ask import AskService
from megent.harness.budget import Budget
from megent.harness.caps import CapGuard
from megent.harness.deliver import DeliverService, Footer
from megent.harness.hints import ResumeHints
from megent.harness.inbox import Inbox
from megent.harness.install import Installer
from megent.harness.jobs import Jobs
from megent.harness.letgo import LetGo
from megent.harness.limits import HABIT_CARD_TIME, HABIT_OBSERVE_EVERY_S, SEND_RETRY_EVERY_S
from megent.harness.lists import NumberedLists
from megent.harness.payloads import Payloads
from megent.harness.pause import PauseService
from megent.harness.plan import PlanStore, PlanTool
from megent.harness.progress import ProgressReporter
from megent.harness.route import TaskRouter
from megent.harness.status import StatusReport
from megent.harness.stuck import StuckWatch
from megent.harness.summary import TaskSummaries
from megent.history.search import HistorySearch, entry_search_text
from megent.mail.index import MailIndex
from megent.mail.learn import DraftsOut, FileLearner, MailLearner
from megent.mail.outbound import MailOutbound, SendExecutor, TrashExecutor
from megent.mail.selfdone import SelfDoneCheck
from megent.mail.smtp import SentCopy, SmtpSender
from megent.mail.sync import MailSync
from megent.mail.tools import MailTools
from megent.weekly.changes import TidyChanges
from megent.weekly.evidence import Evidence
from megent.weekly.forget import WeeklyForget
from megent.weekly.reflect import Reflect
from megent.weekly.runner import WeeklyRunner
from megent.weekly.summary import WeeklySummary
from megent.weekly.tidy import Tidy
from megent.materials.store import MaterialStore
from megent.memory.asklist import AskList, AskPicker
from megent.memory.checks import WriteChecks
from megent.memory.extract import Extractor
from megent.memory.forget import ForgetList, Forgetter
from megent.memory.forget_stage2 import stage2_drops
from megent.harness.snapshots import FileSnapshots
from megent.memory.index import IndexWorker
from megent.memory.recall import Recall
from megent.memory.relate import Relator
from megent.memory.sketch import Sketch
from megent.memory.store import SEARCHABLE, MemoryStore, RecordStatus
from megent.memory.worker import ExtractionWorker, NotedCommands, RememberTool, Summaries, skip_tasks_before_extraction
from megent.models.background import BackgroundModel, bg_health_problems
from megent.profile import ProfileService
from megent.harness.scheduler import LaneScheduler
from megent.control.runner import TaskRunner
from megent.harness.resume import Resumer
from megent.control.stop import StopController
from megent.control.supervisor import AgentAuthorizer, Supervisor
from megent.db import SchemaTooNew, connect, migrate, transaction
from megent.history.store import HistoryStore
from megent.i18n import set_default_lang
from megent.keychain import Keychain, KeychainLocked, KnownSecrets
from megent.logs import log_event, setup_logging
from megent.models.catalog import Slot, build_model, load_providers, slot_choice
from megent.models.gateway import ModelGateway
from megent.models.thinking import ThinkingProber
from megent.outbox import Notifier, OutboxSender, OutboxStore, OutgoingKind
from megent.notes.store import NoteStore
from megent.notes.tool import NoteTool
from megent.paths import Paths
from megent.rpc.peer import ClientAuthorizer
from megent.rpc.server import RpcServer
from megent.hostrun.backend import HostTaskSandbox, SandboxUnavailable, confirm_within
from megent.hostrun.janitor import HostJanitor
from megent.hostrun.notes import HostNotes
from megent.hostrun.procs import ProcRegistry
from megent.hostrun.profile import task_proxy
from megent.schedules.quiet import hold_for, quiet_end
from megent.schedules.rules import local_tz, next_due
from megent.schedules.runner import ScheduleRunner
from megent.schedules.store import ScheduleStore
from megent.secrets.redact import Redactor
from megent.computer.api import HelperComputer, HelperError
from megent.computer.approve import (
    ComputerActExecutor,
    ComputerCtx,
    ComputerUploadExecutor,
    cleanup_uploads,
    drop_stopped_payloads,
    prepare_act,
    prepare_upload,
)
from megent.computer.browser import BrowserInstances
from megent.computer.check import ComputerCheck
from megent.computer.downloads import DownloadLedger, place_in_workdir
from megent.computer.hold import ComputerHold
from megent.computer.takeover import TakeoverService
from megent.computer.tools import ComputerTools
from megent.harness.limits import COMPUTER_CHECK_HOUR
from megent.selfcheck import CheckContext, CheckLoop, run_checks
from megent.settings import Settings
from megent.tasks.store import TaskStore
from megent.tools.gateway import ToolGateway
from megent.tools.registry import ToolRegistry
from megent.tools.service_tools import ServiceTools

log = logging.getLogger("megent.service")

EXIT_ALREADY_RUNNING = 2
EXIT_SCHEMA_TOO_NEW = 3
STARTUP_JANITOR_TIMEOUT_S = 60.0     # [我的判断] 容器服务没响应时最多等这么久，之后照常启动
SHUTDOWN_WAIT_S = 60.0
RECOVERY_MIN_GAP_S = 30.0            # [我的判断] 钥匙串"恢复"后补读、重跑自检，最多 30 秒一次
PARSE_STOP_S = 20.0                  # 单个文件的解析容器等它确认停下的时间（同导入的 STOP_CONFIRM_S）
_RELATE_STATUSES = (RecordStatus.ACTIVE, RecordStatus.GUESS, RecordStatus.DISPUTED)   # 重复复查看这些（Task 10）


class InstanceLock:
    def __init__(self, path: Path):
        self.path = path
        self._fd: int | None = None

    def acquire(self) -> bool:
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self._fd = fd
        return True

    def release(self) -> None:
        if self._fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None

    @staticmethod
    def is_held(path: Path) -> bool:
        try:
            fd = os.open(path, os.O_RDWR)
        except FileNotFoundError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        finally:
            os.close(fd)


class FeishuRuntime:
    """一套飞书：渠道（长连接）、发送循环、补收循环、绑定（Task 28）。"""

    def __init__(self, channel, sender_task: asyncio.Task, backfill_task: asyncio.Task, binding=None):
        self.channel, self.sender_task, self.backfill_task, self.binding = channel, sender_task, backfill_task, binding


async def build_feishu(service: "ControlService") -> FeishuRuntime | None:
    """每次建都重新读一遍 App ID 和 App Secret；Secret 留在这一套自己的内存里（长连接线程里不能读钥匙串）。"""
    from megent.channels.feishu.api import LarkFeishuApi
    from megent.channels.feishu.backfill import Backfill, ReadPosition, backfill_loop
    from megent.channels.feishu.binding import Binding
    from megent.channels.feishu.channel import FeishuChannel
    from megent.channels.feishu.inbound import FeishuInbound
    settings = service.settings
    if not settings.get("channels.feishu.enabled"):
        return None
    app_id = settings.get("channels.feishu.app_id")
    if not app_id:
        log_event(log, "feishu.not_configured", missing="app_id")
        return None
    try:
        secret = await service.keychain.get("feishu:app_secret")
    except KeychainLocked:
        log_event(log, "feishu.not_started", reason="keychain_locked")
        return None
    if not secret:
        log_event(log, "feishu.not_configured", missing="app_secret")
        return None
    getter = lambda: secret                                  # noqa: E731
    api = LarkFeishuApi(app_id, getter)
    positions = ReadPosition(service.conn)
    await service.cards.void_kind("binding")                 # 上次留下的绑定卡清掉（新的 Binding 轮次是空的，旧卡本来也核对不过）
    binding = Binding(settings, service.notifier, service.cards, positions)
    inbound = FeishuInbound(settings, service.intake, api, service.paths, binding=binding, positions=positions)
    channel = FeishuChannel(api, settings, service.cards, service.outbox_store, app_id=app_id,
                            app_secret_getter=getter, inbound=inbound, notifier=service.notifier,
                            stop_all=service.stop_ctl.stop_all, tasks=service.tasks, menu_actions=service.menu_actions,
                            card_image=getattr(service, "_card_png", None))
    channel.start(asyncio.get_running_loop())                # 先 mark_gap，见 Task 26
    started: list[asyncio.Task] = []
    try:
        sender = OutboxSender(channel, service.outbox_store, is_still_valid(service.cards),
                              on_sent=on_sent_recorder(service.cards, "feishu"))
        sender_task = asyncio.create_task(sender.run_forever(service.notifier.wakeup))
        started.append(sender_task)
        backfill = Backfill(api, positions, inbound, settings, connected=lambda: channel.connected,
                            reconnected=channel.backfill_now.is_set)
        backfill_task = asyncio.create_task(backfill_loop(backfill, channel.backfill_now))
        started.append(backfill_task)
    except BaseException:
        # 长连接已经起了：停掉它，不留一套没人管的连接
        for t in started:
            t.cancel()
        await asyncio.gather(*started, return_exceptions=True)
        await channel.stop()
        raise
    return FeishuRuntime(channel, sender_task, backfill_task, binding)


async def teardown_feishu(rt: FeishuRuntime) -> bool:
    """先停发送和补收（没发完的留在库里，下一套接着发），再停长连接；返回"长连接线程确认结束了"。"""
    for t in (rt.sender_task, rt.backfill_task):
        t.cancel()
    await asyncio.gather(rt.sender_task, rt.backfill_task, return_exceptions=True)
    return await rt.channel.stop()


def feishu_alive(rt: FeishuRuntime) -> bool:
    thread = rt.channel._thread
    return (not rt.sender_task.done() and not rt.backfill_task.done()
            and thread is not None and thread.is_alive())


@dataclass
class ServiceDeps:
    model_factory: Callable = build_model
    keychain: Keychain | None = None
    registry: ToolRegistry | None = None
    sandbox_factory: Callable[[str, int, Path], Any] | None = None
    channels_factory: Callable | None = None       # 替换 build_feishu（测试用）；参数是 ControlService
    smtp: object | None = None
    computer_api: Any = None


class ControlService:
    def __init__(self, paths: Paths, deps: ServiceDeps | None = None):
        self.paths = paths
        self.deps = deps or ServiceDeps()
        self.boot_id = ""
        self.startup_clean = False
        self.checks: list = []
        self.client_srv: RpcServer | None = None
        self.started = asyncio.Event()        # 客户端接口、飞书、后台循环都起来了

    async def run(self, stop_event: asyncio.Event | None = None) -> int:
        stop_event = stop_event or asyncio.Event()
        lock = InstanceLock(self.paths.lock_file)
        if not lock.acquire():
            return EXIT_ALREADY_RUNNING
        try:
            spawned = SpawnScope()
            with spawned.activate():
                return await self._run_locked(stop_event, spawned)
        finally:
            lock.release()

    async def _push_clients(self, method: str, params: dict) -> None:
        """推给已连接的客户端（client.sock 起来之前没有人可推）。notify 永远不抛、不卡。"""
        srv = self.client_srv
        if srv is not None:
            await srv.notify({"client"}, method, params)

    async def _run_locked(self, stop_event: asyncio.Event, spawned: SpawnScope) -> int:
        paths, deps = self.paths, self.deps
        known = KnownSecrets()
        redactor = Redactor(known.values)          # 全服务只用这一个（附录 G）
        # 2. 日志、数据库
        setup_logging(paths, redactor)
        conn = connect(paths.db)
        keychain = None
        agent_srv = None
        conn_host = None
        self.client_srv = None
        self.smtp_sent = getattr(deps.smtp, "sent", None)
        background: list[asyncio.Task] = []
        try:
            try:
                migrate(conn)
            except SchemaTooNew as e:
                log_event(log, "service.schema_too_new", error=str(e))
                return EXIT_SCHEMA_TOO_NEW
            # 3. 一次性升级清理 + 这次运行的编号；恢复任何任务前先清掉上次实例留下的进程
            if not conn.execute("SELECT 1 FROM migration_tasks WHERE name=?", ("host_run_upgrade",)).fetchone():
                shutil.rmtree(paths.pkg_cache, ignore_errors=True)
                with transaction(conn):
                    conn.execute("INSERT OR IGNORE INTO migration_tasks (name) VALUES (?)", ("host_run_upgrade",))
                log_event(log, "host_run.upgraded", pkg_cache=str(paths.pkg_cache))
            self.boot_id = boot_id = secrets.token_hex(6)
            self.proc_registry = proc_registry = ProcRegistry(paths, boot_id)
            janitor = HostJanitor(proc_registry)
            self.startup_clean = await confirm_within(janitor.cleanup_other_boots(boot_id),
                                                      STARTUP_JANITOR_TIMEOUT_S, "janitor.startup")
            # 4. 自检：第 5 步造好 check_loop，第 8 步起它（起来就跑一次，之后每 10 分钟或有人 request() 时重跑）
            self.checks = []
            # 5. 各个组件
            settings = Settings(conn)
            book = PromptBook(conn, settings)
            install(book)
            book.reconcile_defaults()
            use_prompt_book(book)
            set_default_lang(settings.get("ui.language"))
            keychain = deps.keychain or Keychain()
            keychain.on_value = known.add
            check_ctx = CheckContext(paths, conn, settings, keychain, proc_registry)

            async def run_selfcheck():
                # 顺带补脱敏清单：启动时钥匙串锁着、后来用户点了允许的 key，这时才读得到
                await known.refresh(keychain, settings.secret_names())
                return await run_checks(check_ctx)

            def on_checks(results):
                self.checks = results
            # 先造好 check_loop，再接 on_recovered：启动时钥匙串刚好解锁、回调先到，check_loop 也已经在了
            self.check_loop = check_loop = CheckLoop(run_selfcheck, on_checks)

            last_recovery = [float("-inf")]

            async def on_keychain_recovered():
                # 最短间隔：一个 key 一直读不出（点了"拒绝"）、别的读得出时，每次读得出都算"恢复"，
                # 恢复又去读那几个 key……不设间隔会一秒几千次（Task 32 审阅）
                now = time.monotonic()
                if now - last_recovery[0] < RECOVERY_MIN_GAP_S:
                    return
                last_recovery[0] = now
                await known.refresh(keychain, settings.secret_names())
                check_loop.request()
            keychain.on_recovered = on_keychain_recovered
            await known.refresh(keychain, settings.secret_names())
            history = HistoryStore(conn, redactor)
            tasks = TaskStore(conn, redactor)
            notifier = Notifier(conn, lambda: ["feishu"] if settings.get("channels.feishu.enabled") else [],
                                self._push_clients, redactor=redactor)
            cards = CardService(conn, notifier, self._push_clients)
            self.wakeup = wakeup = asyncio.Event()
            self.summaries_wake = asyncio.Event()
            self.mail_wake = asyncio.Event()
            self.budget = budget = Budget(conn, settings)
            self.gate = gate = StepGate(tasks)
            self.calls = calls = ToolCallLog(conn)
            self.plans = plans = PlanStore(conn)
            model_gw = ModelGateway(tasks, history, settings, keychain, model_factory=deps.model_factory,
                                    gate=gate, budget=budget, push=self._push_clients)
            self.thinking_prober = thinking_prober = ThinkingProber(
                settings, keychain, model_factory=deps.model_factory, budget=budget, push=self._push_clients,
            )
            self.pause = pause = PauseService(conn, tasks, settings, notifier, wakeup.set)

            registry = deps.registry or ToolRegistry()
            boot_id = self.boot_id
            # 5a. 记忆服务：索引、材料库、写入检查、记忆库、后台模型、召回、服务端工具
            self.index_wakeup = index_wakeup = asyncio.Event()

            def history_text(eid: int) -> str | None:
                try:
                    return entry_search_text(history.get(eid))
                except KeyError:
                    return None
            self.index = index = IndexWorker(
                conn, history_text=history_text,
                chunk_text=lambda cid: (ch.text if (ch := materials.chunk(cid)) else None))
            materials = MaterialStore(conn, redactor, on_replaced=lambda old, new: self._review_citing(old))
            checks = WriteChecks(conn, redactor, material_path=materials.rel_path, material_live=materials.is_live)
            self.memory = memory = MemoryStore(conn, checks, on_change=index_wakeup.set)
            self.materials = materials
            self.bg = bg = BackgroundModel(conn, settings, keychain, redactor, model_factory=deps.model_factory,
                                           budget=budget)
            asklist = AskList(conn)
            relator = Relator(conn, memory, materials, bg, asklist,
                              similar=lambda drawer, content, persona="pe_me": recall.memory_hits(
                                  drawer, [content], statuses=_RELATE_STATUSES, persona=persona))
            extractor = Extractor(conn, memory, materials, bg, checks, names=lambda: settings.get("profile.names"),
                                  place=relator.place)
            self.sketch = sketch = Sketch(conn, memory, bg)
            self.recall = recall = Recall(conn, memory, HistorySearch(conn), materials, history,
                                          sketch_text=sketch.text_for)
            summaries = Summaries(conn)
            remember = RememberTool(conn, history, memory, relator, notifier, cards, summaries)
            self.service_tools = service_tools = ServiceTools(recall, remember=remember)
            self.snapshots = snapshots = FileSnapshots(conn, paths)
            sandbox_for = lambda tid: self.runner.sandbox_for(tid)
            self.jobs = jobs = Jobs(conn, paths, sandbox_for, proc_registry)
            self.installer = installer = Installer(conn, paths, plans, sandbox_for, redactor=redactor)
            self.notes = notes = NoteStore(conn, redactor, calls)
            self.summaries2 = summaries2 = TaskSummaries(conn, tasks, history, bg)
            self.profiler = profiler = TaskProfiler(conn, history, bg)
            self.habit_applier = habit_applier = HabitApplier(conn, memory, history)
            recall.notes_for = notes.search
            recall.summary_for = summaries2.summary_for
            recall.habits = habit_applier
            self.stuck = stuck = StuckWatch(conn, tasks, calls, plans, cards, asklist)
            self.caps = caps = CapGuard(conn, tasks, settings, calls, plans, notifier, paths, pause)
            pause.on_cap_continue = caps.on_continue
            gate.add_check(caps.check)
            sandbox_factory = deps.sandbox_factory or (
                lambda tid, gen, workdir: HostTaskSandbox(
                    paths, settings, proc_registry, tid, gen, workdir, tasks.get(tid).drawer.value))
            tool_gw = ToolGateway(tasks, history, registry, sandbox_for, service=service_tools, calls=calls,
                                  gate=gate, notifier=notifier, plan_done=lambda tid: p.done if (p := plans.get(tid)) else None,
                                  stuck=stuck, snapshots=snapshots, jobs=jobs)
            # 5b. 考题库（Forgetter 要用）、忘掉、小结、"记下了哪些"、任务结束提取
            exam = ExamBank(conn, materials)
            self.forgetter = forgetter = Forgetter(
                conn, memory, history, materials, paths, ForgetList(paths.forget_list_file), asklist,
                sketch_drop=sketch.drop_record, exam_drop=exam.on_material_forgotten,
                exam_drop_record=exam.on_record_forgotten)
            forgetter.entry_drops, forgetter.any_drops, forgetter.record_drops = stage2_drops(conn, paths)
            noted = NotedCommands(conn, memory, notifier, summaries)
            self.extraction_worker = extraction_worker = ExtractionWorker(
                conn, extractor, history, tasks, notifier, summaries, recall, memory,
                rebuild_items=forgetter.rebuild_items)
            # 5c. 初稿、通读、首次导入、"复制我"、我的档案、考题、消息路由
            supervisor = Supervisor(paths)
            self.turns = turns = TurnControl(tasks, history)
            self.agent_api = api = AgentApi(tasks, model_gw, tool_gw, supervisor, turns, pause=pause)
            notifier.hold_for = partial(hold_for, conn, settings)
            parse_one = self._parse_one_factory(paths, settings, proc_registry)
            drafts = DraftWriter(conn, paths, memory, materials, sketch, bg, notifier, cards)
            self.exam_runner = exam_runner = ExamRunner(conn, exam, bg, recall, memory, materials, settings, cards,
                                                        notifier, extractor=extractor)

            self.mail_index = mail_index = MailIndex(conn)
            self.mail_sync = mail_sync = MailSync(conn, settings, keychain, mail_index)
            self.ledger = ledger = ActionLedger(conn)
            self.drafts_out = drafts_out = DraftsOut(conn, redactor)
            self.mail_tools = mail_tools = MailTools(conn, settings, mail_sync, mail_index, ledger, exam, paths,
                                                    redactor, drafts_out=drafts_out.mail)
            self.mail_learner = mail_learner = MailLearner(conn, drafts_out, mail_sync)
            self.file_learner = file_learner = FileLearner(conn, drafts_out, paths, parse_one)
            self.sent_swap = sent_swap = SentSwap(conn, settings, mail_sync, exam, exam_runner, budget, cards, notifier)
            mail_sync.on_sent, mail_sync.on_cycle = mail_learner.on_sent, mail_learner.cycle
            # MailSync handles exam swapping once the mail connections are closed, including cycles with no new mail.
            mail_sync.swap = mail_tools.swap = sent_swap

            self.lookup = lookup = LookupWatch(conn, settings)
            self.rollouts = rollouts = Rollouts(conn, settings, exam_runner, budget, cards, notifier, book=book)
            self.bench = bench = BgBench(conn, bg)
            self.model_switch = model_switch = ModelSwitch(conn, settings, exam_runner, rollouts, cards, notifier,
                                                          lookup=lookup, bench=bench,
                                                          on_work_changed=thinking_prober.schedule)
            self.habit_observer = habit_observer = HabitObserver(conn, history, profiler, bg, settings)
            self.habit_cards = habit_cards = HabitCards(conn, memory, history, cards, bg, settings)
            self.lists = lists = NumberedLists(conn)
            self.schedule_store = schedule_store = ScheduleStore(conn, settings, cards, notifier, budget, tasks)
            self.schedule_runner = schedule_runner = ScheduleRunner(
                conn, settings, schedule_store, tasks, history, notifier, summaries2, notes, lists, wakeup.set)

            async def work_slot_ready() -> bool:
                choice = slot_choice(settings, Slot.WORK)
                if choice is None or choice.provider_id not in load_providers(settings):
                    return False
                try:
                    return bool(await keychain.get(f"model:{choice.provider_id}"))
                except KeychainLocked:
                    return False

            self.hints = hints = ResumeHints(conn, tasks, settings, notifier, budget, model_gw, work_slot_ready)
            self.status = status = StatusReport(conn, tasks, plans)
            self.ask = ask = AskService(conn, tasks, history, cards, plans, wakeup.set)
            self.inbox = inbox = Inbox(conn, tasks, history, notifier, paths, wakeup.set)
            inbox.file_learner = file_learner
            self.progress = progress = ProgressReporter(conn, tasks, plans, notifier, spend=budget.task_spend,
                                                        extra_lines=[installer.report_line])
            self.footer = footer = Footer(conn, notes_written=notes.written_in)
            footer.extra.extend([installer.report_line, schedule_runner.skipped_line, rollouts.upgraded_line,
                                 model_switch.background_line, lookup.told_line])
            self.deliver = deliver = DeliverService(conn, tasks, history, calls, notifier, paths, ask, footer, wakeup.set)
            deliver.drafts_out_file = drafts_out.file
            service_tools.register("Plan", PlanTool(plans, progress))
            service_tools.register("Ask", ask.tool)
            service_tools.register("Deliver", deliver.tool)
            service_tools.register("Note", NoteTool(notes))
            service_tools.register("InstallPackages", installer.tool)
            jobs.register(service_tools)
            mail_tools.register(service_tools)
            self.host_notes = host_notes = HostNotes(conn, paths, settings)
            for hook in (host_notes.step_hook, inbox.step_hook, ask.step_hook, caps.step_hook,
                         habit_applier.step_hook):
                turns.add_step_hook(hook)
            for hook in (inbox.end_hook, ask.end_hook, deliver.fast_end_hook, deliver.end_hook):
                turns.add_end_hook(hook)

            async def after_first_review():
                await exam_runner.after_first_review()
                self.recovery.request()

            self.review = review = ReviewService(conn, memory, drafts, summaries, bg, notifier, asklist, sketch,
                                                 materials, parse_one, on_closed=after_first_review,
                                                 on_run_done=lambda run_id: pipeline.mark_done(run_id))
            self.pipeline = pipeline = ImportPipeline(
                conn, paths, settings, materials, extractor, bg, notifier, cards, exam, recall, index,
                parse_factory=lambda run_id: make_parse_runner(paths, settings, proc_registry, run_id),
                write_draft=lambda run_id: drafts.write("draft", run_id=run_id))
            picker = AskPicker(conn, memory, asklist)
            self.copyme = copyme = CopyMe(
                conn, history=history, memory=memory, recall=recall, picker=picker, asklist=asklist,
                extractor=extractor, materials=materials, sketch=sketch, summaries=summaries, notifier=notifier,
                cards=cards, bg=bg, settings=settings, exam=exam, parse_one=parse_one, push=self._push_clients)
            self.profile = profile = ProfileService(conn, memory, drafts, bg, notifier)
            self.router = router = MessageRouter(
                conn, settings=settings, notifier=notifier, cards=cards, history=history, tasks=tasks,
                copyme=copyme, review=review, noted=noted, forgetter=forgetter, summaries=summaries,
                profile=profile, exam=exam_runner, memory=memory, push=self._push_clients)
            self.task_router = task_router = TaskRouter(conn, tasks, history, cards, bg, notifier)
            self.commands = commands = HarnessCommands(conn, tasks=tasks, history=history, notifier=notifier,
                                                        cards=cards, inbox=inbox, task_router=task_router,
                                                        forgetter=forgetter)
            commands.pause, commands.snapshots, commands.lists = pause, snapshots, lists
            commands.recall, commands.memory, commands.notes = recall, memory, notes
            commands.schedules, commands.schedule_runner = schedule_store, schedule_runner
            commands.bg, commands.rollouts = bg, rollouts
            commands.model_switch, commands.status = model_switch, status
            router.add_commands(commands)

            # ---- Stage 3 wiring ----
            payloads = self.payloads = Payloads(paths)
            approvals = self.approvals = ApprovalStore(conn, settings, ledger, payloads)
            smtp = self.smtp = deps.smtp if deps.smtp is not None else SmtpSender(settings, keychain)
            sent_copy = SentCopy(conn, settings, mail_sync)
            selfdone = SelfDoneCheck(conn, mail_sync, read_body=mail_tools.body_of)

            letgo = self.letgo = LetGo(conn, tasks, profiler, cards, notifier, approvals)
            letgo.register(cards)
            ask.letgo = letgo
            mail_learner.on_outcome = lambda tid, clean, excerpt="": spawn(
                letgo.record(tid, clean, "draft", excerpt), what="letgo.signal"
            )

            outbound = self.outbound = MailOutbound(
                conn, settings, mail_sync, ledger, approvals, cards, notifier, selfdone,
                sandbox_for, paths, redactor, exam, payloads, letgo=letgo, drafts_out=drafts_out.mail,
            )
            outbound.register(service_tools)

            send_ex = self.send_ex = SendExecutor(
                conn, settings, ledger, approvals, cards, notifier, smtp, sent_copy, selfdone,
                payloads, letgo=letgo, drafts_out=drafts_out.mail,
            )
            send_ex.register(cards)
            trash_ex = self.trash_ex = TrashExecutor(
                conn, settings, ledger, approvals, cards, notifier, mail_tools, payloads,
            )
            trash_ex.register(cards)
            fw_ex = self.fw_ex = FileWriteExecutor(
                conn, settings, ledger, approvals, cards, notifier, payloads, paths,
            )
            fw_ex.register(cards)
            wb_ctx = WritebackContext(
                conn, settings, ledger, approvals, cards, notifier, payloads, sandbox_for, paths,
            )
            service_tools.register("FilePrepareWrite", partial(prepare_write, wb_ctx))
            commands.paths = paths

            fetch = self.fetch = SafeFetch()
            conn_host = self.conn_host = ConnectorHost(conn, paths, keychain, settings, fetch=fetch)
            conn_registry = ConnectorRegistry()
            conn_store = self.conn_store = ConnectorStore(conn)
            conn_cards = self.conn_cards = ConnectorCards(
                conn, conn_store, conn_host, keychain, cards, notifier, approvals,
            )
            conn_installer = self.conn_installer = ConnectorInstaller(
                conn, paths, settings, conn_store, conn_host, conn_registry,
                keychain=keychain, cards=cards, approvals=approvals, cards_flow=conn_cards,
            )
            conn_cards._on_remove = conn_installer.remove
            conn_cards.register(cards)
            conn_tools = self.conn_tools = ConnectorTools(
                conn, tasks, plans, conn_store, conn_installer, conn_registry, conn_cards,
                host=conn_host, approvals=approvals,
            )
            conn_tools.ledger, conn_tools.cards, conn_tools.notifier = ledger, cards, notifier
            conn_tools.register(service_tools)
            conn_ex = self.conn_ex = ConnectorExecutor(
                conn, conn_store, conn_host, ledger, approvals, cards, notifier, payloads,
            )
            conn_ex.register(cards)

            async def oauth_notice(cid, prompt):
                connector = conn_store.get(cid)
                if connector is not None:
                    await cards.create(connector.get("installed_by_task"), "connector_notice", prompt,
                        [CardOption("ok", label_key="connector.option.ok")],
                        data={"drawer": connector["drawer"], "connector_id": cid})

            oauth = self.oauth = OAuthFlows(conn, conn_store, keychain, settings, known, fetch, notify=oauth_notice)
            conn_host.remote_headers, conn_host.oauth = oauth.headers_for, oauth
            admin = self.connector_admin = ConnectorAdmin(conn, conn_store, approvals, cards, host=conn_host,
                connector_cards=conn_cards, settings=settings, fetch=fetch, keychain=keychain, known=known,
                oauth=oauth, registry=conn_registry, installer=conn_installer, executor=conn_ex)
            oauth._on_login = admin.after_login
            conn_tools._admin = admin

            skills = self.skills = SkillStore(conn, paths)
            try:
                synced = sync_presets(conn, paths, skills)
                log_event(log, "skills.presets_synced", **{k: len(v) for k, v in synced.items()})
            except Exception as exc:                      # 预置技能包装不上不挡启动
                log_event(log, "skills.presets_failed", error_type=type(exc).__name__)
            doctools = self.doctools = DocTools(paths, conn_installer.runtime, proxy=lambda: task_proxy(settings))
            skill_tools = self.skill_tools = SkillTools(conn, paths, skills, tasks, notifier)
            skill_tools.doctools_ready = doctools.ready
            skill_tools.register(service_tools)
            recall.skills = skill_tools.catalog_text
            footer.extra.append(used_line_for(conn))
            skill_hints = self.skill_hints = SkillHints(conn, notifier)
            habit_observer.on_unchanged = skill_hints.on_unchanged
            importer = self.skill_importer = SkillImporter(conn, paths, skills, fetch, bg, settings,
                connectors_titles=lambda d: [c["title"] for c in conn_store.live(d)])
            guard = self.skill_guard = SkillDraftGuard(conn, paths)
            guard.bind_notifier(notifier)
            forgetter.entry_drops.append(guard.on_entries_dropped)
            forgetter.any_drops.append(guard.on_any_drop)
            forgetter.record_drops.append(guard.on_record_dropped)
            notes.on_changed.append(guard.sweep)
            router.skill_guard = commands.skill_guard = guard
            exporter = self.skill_exporter = SkillExporter(conn, paths, history, tasks, plans, notes, recall,
                recall.habits, bg, notifier, file_text=file_text_from(parse_one), settings=settings,
                redactor=redactor, store=skills)
            exporter.guard = guard
            commands.skill_exporter, commands.skill_importer, commands.skill_hints = exporter, importer, skill_hints
            from megent.plugins.admin import PluginAdmin
            from megent.plugins.importer import PluginImporter
            from megent.plugins.store import PluginStore
            plugin_store = self.plugin_store = PluginStore(conn, paths)
            plugin_admin = self.plugin_admin = PluginAdmin(conn, plugin_store, skills, conn_store, admin, cards, conn_host)
            plugin_importer = self.plugin_importer = PluginImporter(
                conn, paths, importer, plugin_store, skills, conn_store, admin, fetch, bg, settings,
                plugin_admin=plugin_admin, keychain=keychain,
            )

            ledger_view = self.ledger_view = LedgerView(conn, ledger)
            commands.ledger_view = ledger_view
            commands.letgo = letgo
            commands.connectors, commands.installer = admin, conn_installer

            evidence = self.evidence = Evidence(conn)
            mail_learner.evidence = router.evidence = ask.evidence = relator.evidence = exam_runner.evidence = evidence

            weekly_forget = self.weekly_forget = WeeklyForget(conn, cards)
            forgetter.record_drops.append(weekly_forget.on_record_dropped)
            forgetter.entry_drops.append(weekly_forget.on_entries_dropped)
            forgetter.any_drops.append(weekly_forget.on_any_drop)
            router.weekly_forget = weekly_forget
            commands.weekly_forget = weekly_forget

            tidy_changes = self.tidy_changes = TidyChanges(conn, memory, notes)
            tidy = self.tidy = Tidy(conn, memory, notes, sketch, asklist, bg, tidy_changes, redactor=redactor)
            reflect = self.reflect = Reflect(
                conn, memory, habit_applier, evidence, bg, sketch, cards, notifier,
                profiles=profiler.get, schedules=schedule_store, history=history, redactor=redactor,
            )
            reflect.register(cards)
            weekly_summary = self.weekly_summary = WeeklySummary(conn, cards, notifier, tidy_changes)
            weekly = self.weekly = WeeklyRunner(conn, settings, tidy, reflect, weekly_summary)
            commands.weekly = commands.weekly_summary = weekly_summary

            # ---- 阶段 4：agent 直接用这台 Mac ----
            async def on_computer_connect(info):
                computer_browser.helper_connected(info.instance)
                await computer_hold.resync(info)

            computer_api = self.computer_api = deps.computer_api or HelperComputer(
                paths.computer_socket,
                on_file=lambda d, n, i: computer_downloads.on_file(d, n, i),
                on_connect=on_computer_connect,
            )
            computer_browser = self.computer_browser = BrowserInstances(paths, settings, computer_api)
            computer_browser.ensure_dirs()
            computer_hold = self.computer_hold = ComputerHold(conn, settings, computer_api, tasks, check=None)
            computer_downloads = self.computer_downloads = DownloadLedger(conn, paths, computer_hold)
            computer_check = self.computer_check = ComputerCheck(
                settings, computer_api, computer_browser, computer_downloads,
            )
            computer_hold.check = computer_check
            check_ctx.computer_check = computer_check

            async def _on_computer_check_failed(problems):
                what = "；".join(p.what for p in problems)
                with transaction(conn):
                    oid = notifier.enqueue(
                        None, OutgoingKind.TEXT,
                        {"text_key": "computer.check_failed", "params": {"what": what}},
                        purpose="notice",
                    )
                await notifier.announce(oid)

            computer_hold.on_check_failed = _on_computer_check_failed

            async def _on_computer_resync():
                await computer_api.watch([str(paths.downloads_dir(d)) for d in ("work", "personal")])
                computer_downloads.scan("work")
                computer_downloads.scan("personal")

            computer_hold.on_resync = _on_computer_resync
            async def fetch_computer_download(tid, name, src):
                identity = computer_downloads.source_identity(tid, name, src)
                return await asyncio.to_thread(
                    place_in_workdir, paths.task_dirs(tid).work, "from_computer", name, src,
                    expected_identity=identity,
                )

            computer_tools = self.computer_tools = ComputerTools(
                conn, settings, computer_api, computer_hold, computer_browser, computer_downloads, tasks,
                fetch_into=fetch_computer_download,
                pause_task=lambda tid, r: pause.pause_task(tid, by="system", reason=r),
            )
            async def notify_computer_refusal(tid):
                with transaction(conn):
                    oid = notifier.enqueue(tid, OutgoingKind.TEXT, {"text_key": "computer.refused_pause", "params": {}})
                await notifier.announce(oid)

            computer_tools.on_refused_pause = notify_computer_refusal
            computer_tools.register(service_tools)
            comp_ctx = ComputerCtx(
                conn, settings, ledger, approvals, cards, notifier, payloads, paths,
                computer_api, computer_hold, computer_tools,
            )
            service_tools.register("ComputerPrepareAct", partial(prepare_act, comp_ctx))
            service_tools.register("ComputerChooseFile", partial(prepare_upload, comp_ctx))
            comp_act_ex = self.computer_act_ex = ComputerActExecutor(
                comp_ctx, on_human=lambda tid: takeover.auto(tid),
            )
            comp_up_ex = self.computer_up_ex = ComputerUploadExecutor(
                comp_ctx, on_human=lambda tid: takeover.auto(tid),
            )
            comp_act_ex.register(cards)
            comp_up_ex.register(cards)
            takeover = self.takeover = TakeoverService(
                conn, tasks, pause, computer_hold, notifier, [comp_act_ex, comp_up_ex], computer_api,
            )
            computer_tools.on_human = takeover.auto
            commands.takeover = takeover
            ask.on_takeover = lambda tid: takeover.takeover(tid, by="user")

            def _card_png(card_id: str) -> bytes | None:
                try:
                    card = cards.get(card_id)
                    if card.status == "open" and card.kind in ("computer_act", "computer_upload"):
                        return payloads.read_file(card.data["action_id"], "shot.png")
                except Exception:
                    return None
                return None

            self._card_png = _card_png
            deliver.blockers.append(
                lambda tid: "还有电脑操作的卡在等用户批，批完或作废之后再交付。"
                if computer_hold.pending_card(tid) else None
            )
            footer.extra.append(computer_tools.presses_line)

            self.runner = runner = TaskRunner(paths, tasks, history, settings, supervisor, sandbox_factory,
                                              registry, notifier, api, recall=recall, inbox=inbox, snapshots=snapshots,
                                              jobs=jobs, installer=installer, profiler=profiler, lookup=lookup)
            self.stop_ctl = stop_ctl = StopController(tasks, runner, supervisor, cards, notifier,
                                                      model_gw=model_gw, janitor=janitor,
                                                      extra_stoppers=[pipeline.cancel],
                                                      payloads=payloads)
            async def end_computer_task(tid):
                await computer_hold.on_task_ended(tid)
                computer_tools.clear_shot(tid)

            runner.on_terminal = end_computer_task

            async def clean_stopped_computer(ids, single):
                # A completed task can still have open approvals. Its stop has no
                # active task IDs, but the committed void receipts still need cleanup.
                if not ids or not single:
                    drop_stopped_payloads(comp_ctx)
                if not single:
                    await computer_hold.force_release()
                    computer_tools.latest_shots.clear()
                    # The agent's window grant is a setting like computer.enabled; stopping work keeps it.
                else:
                    for tid in ids:
                        drop_stopped_payloads(comp_ctx, tid)
                        await end_computer_task(tid)

            stop_ctl.on_committed_stop = clean_stopped_computer
            stop_ctl.inbox = inbox
            commands.stop = stop_ctl
            self.resumer = resumer = Resumer(conn, tasks, history, current_step=plans.current_step,
                                             verify=mail_tools.verify, skip=proc_registry.unclean)
            runner.on_unconfirmed = stop_ctl.adopt
            if not self.startup_clean:
                async def finish_startup_cleanup():
                    return await janitor.cleanup_other_boots(boot_id)
                stop_ctl.adopt_startup_cleanup(finish_startup_cleanup)
            self.outbox_store = OutboxStore(conn)
            self.intake = intake = Intake(conn, paths, tasks, history, stop_ctl.stop_all, wakeup.set,
                                         push=self._push_clients, router=router, task_router=task_router, inbox=inbox)
            self.menu_actions = {"copy_me": lambda: copyme.start("feishu"), "my_profile": profile.export,
                                 "pause_all": pause.pause_all, "continue": pause.continue_all}
            self.registry = registry
            self.conn, self.settings, self.tasks, self.history = conn, settings, tasks, history
            self.notifier, self.cards, self.model_gw, self.supervisor = notifier, cards, model_gw, supervisor
            self.keychain, self.known_secrets, self.redactor = keychain, known, redactor
            self.stop_ctl, self.paths = stop_ctl, paths
            build = deps.channels_factory or build_feishu
            self.keeper = keeper = ChannelKeeper("feishu", lambda: settings.get("channels.feishu.enabled")
                                                 and not settings.get("system.quarantine"),
                                                 lambda: build(self), teardown_feishu, alive=feishu_alive)
            def unclean_health() -> list[dict]:
                out = []
                for tid in sorted(proc_registry.unclean()):
                    try:
                        title = tasks.get(tid).title
                    except KeyError:
                        title = tid
                    out.append({"text_key": "health.procs_unclean", "params": {"title": title}})
                return out

            self.health = health = HealthView(
                lambda: self.checks, model_gw, self.outbox_store,
                lambda: [keeper.channel.channel] if keeper.channel is not None else [],
                stop_problem=stop_ctl.health_problem,
                not_running=lambda: ["feishu"] if keeper.not_running() else [],
                extra=[mail_sync.health_problems, unclean_health,
                       conn_installer.health_problems, conn_host.health_problems,
                       lambda: bg_health_problems(conn)],
                settings=settings)

            async def resume_closing() -> int:
                if settings.get("system.quarantine"):
                    return 0
                return await review.resume_closing()

            async def resume_rollout() -> int:
                if settings.get("system.quarantine") or settings.get("system.paused_all"):
                    return 0
                return int(await rollouts.check_prompt() is not None)

            async def resume_model_switch() -> int:
                return len(await model_switch.start())

            self.recovery = recovery = Recovery([("forget", router.resume_forgetting), ("routed", router.resume_pending),
                                                 ("closing", resume_closing), ("rollout", resume_rollout),
                                                 ("model_switch", resume_model_switch)])
            router.on_retry = review.on_retry = recovery.request

            async def after_continue_all():
                recovery.request()
                await schedule_runner.tell_missed()
                for ex in (send_ex, trash_ex, conn_ex, fw_ex, comp_act_ex, comp_up_ex):
                    await ex.sweep(resume=True)
            pause.after_continue_all = after_continue_all

            def recheck_settings():
                check_loop.request()
                recovery.request()
                self.mail_wake.set()

            self.client_api = client_api = ClientApi(
                conn, settings, keychain, cards, notifier, intake, stop_ctl.stop_all, health,
                lambda: getattr(keeper.channel, "binding", None), self.on_channel_change, known,
                push=self._push_clients, recheck=recheck_settings, copyme=copyme, profile=profile,
                pipeline=pipeline, pause=pause, budget=budget, snapshots=snapshots, notes=notes,
                schedules=schedule_store, plans=plans, calls=calls, model_switch=model_switch,
                stop_task=stop_ctl.stop_task, tasks=tasks, prompts=book, rollouts=rollouts,
                approvals=approvals, ledger_view=ledger_view, letgo=letgo, connectors=conn_store,
                connector_cards=conn_cards, installer=conn_installer, weekly=weekly_summary,
                tidy_changes=tidy_changes, paths=paths,
                connector_admin=admin, oauth=oauth, pastes=PasteBook(), registry=conn_registry,
                fetch=fetch, skills=skills, skill_importer=importer, skill_exporter=exporter,
                plugins=plugin_store, plugin_importer=plugin_importer, plugin_admin=plugin_admin,
                memory=memory, materials=materials, thinking_prober=thinking_prober,
                computer=SimpleNamespace(
                    hold=computer_hold, takeover=takeover, check=computer_check,
                    browser=computer_browser, card_png=_card_png,
                ),
            )
            # The client's menu bar icon follows who holds the computer.
            computer_hold.on_change = lambda: self._push_clients("home.changed", {})
            keychain.on_late = client_api.on_keychain_late      # 钥匙串超时后晚到的写入、删除由它补做（Task 4）
            # 6a. 只做不调模型的本地恢复：钥匙串锁着、没配密钥、模型不通，服务照样起得来
            await self._local_recovery(conn, forgetter, index, settings, notifier, cards=cards,
                                       weekly_forget=weekly_forget, skill_guard=guard)
            # 6. 起渠道和调度之前：做到一半的、没清完的"停"、收消息时崩溃留下的附件
            quarantined = settings.get("system.quarantine")
            if not quarantined:
                released, charged = budget.recover_after_crash()
                log_event(log, "budget.recovered", released=released, charged=charged)
                await resumer.continue_interrupted("控制服务重启")
                await inbox.sweep_finished()
            await stop_ctl.resume_unfinished(self.startup_clean)
            intake.sweep_orphans()
            payloads.sweep(conn)
            drop_stopped_payloads(comp_ctx)
            cleanup_uploads(paths)
            await computer_hold.startup()
            if settings.get("computer.enabled"):
                with contextlib.suppress(HelperError):
                    await computer_api.watch([str(paths.downloads_dir(d)) for d in ("work", "personal")])
            if not quarantined:
                for ex in (send_ex, trash_ex, conn_ex, fw_ex, comp_act_ex, comp_up_ex):
                    await ex.recover()
            skip_tasks_before_extraction(conn)        # 只在第一次：阶段 0 时结束的任务不提取（花钱要用户同意）
            # 7. agent.sock、client.sock
            agent_srv = RpcServer(paths.agent_socket, api.handlers(), AgentAuthorizer(supervisor), AGENT_ALLOWED,
                                  cancel_on_disconnect=AGENT_CANCEL_ON_DISCONNECT)
            await agent_srv.start()
            self.client_srv = RpcServer(paths.client_socket, client_api.handlers(),
                                        ClientAuthorizer(lambda: settings.get("client.requirement")), CLIENT_ALLOWED)
            await self.client_srv.start()
            if not quarantined:
                thinking_prober.schedule()
            # 8. 渠道、调度循环、停止的重试
            await keeper.ensure()
            background.append(asyncio.create_task(keeper.run_forever()))
            self.scheduler = LaneScheduler(tasks, settings, runner.run_one, on_error=runner.fail_after_error,
                                           held=snapshots.restoring.__contains__)
            background.append(asyncio.create_task(self.scheduler.run_forever(wakeup)))
            background.append(asyncio.create_task(stop_ctl.run_retry_forever()))
            background.append(asyncio.create_task(health.watch(self._push_clients)))
            background.append(asyncio.create_task(check_loop.run_forever()))
            # 8a. 要调模型的收尾放在后台补做（客户端和飞书已经起来了，补做失败也不挡你连上来改设置）
            background.append(asyncio.create_task(recovery.watch()))
            background.append(asyncio.create_task(index.run_forever(index_wakeup)))
            if not quarantined:
                for worker in (extraction_worker.run_forever(asyncio.Event()), self._copyme_idle(copyme),
                               Snapshots(paths, conn).run_forever(after_snapshot=snapshots.prune),
                               self._resume_import(pipeline), summaries2.run_forever(self.summaries_wake),
                               self._observe_habits(habit_observer), self._daily_habit_cards(habit_cards, settings),
                               mail_sync.run_forever(self.mail_wake), file_learner.run_forever(),
                               schedule_runner.run_forever(), hints.run_forever(),
                               self._sweep_executors_forever(send_ex, trash_ex, conn_ex, fw_ex, comp_act_ex, comp_up_ex),
                               self._reap_connectors_forever(conn_host),
                               self._refresh_oauth_forever(oauth),
                               self._skill_housekeeping_forever(exporter, importer),
                               doctools.run_forever(),
                               self._computer_housekeeping_forever(
                                   computer_hold, takeover, computer_downloads, computer_check, settings,
                                   _on_computer_check_failed,
                               ),
                               weekly.run_forever(stop_event)):
                    background.append(asyncio.create_task(worker))
            log_event(log, "service.started", boot_id=self.boot_id, startup_clean=self.startup_clean)
            self.started.set()
            # 9. 等关闭
            await self._wait_for_stop(stop_event)
            log_event(log, "service.stopping")
            for t in background:
                t.cancel()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.gather(*background, return_exceptions=True), SHUTDOWN_WAIT_S)
            background.clear()
            await conn_host.stop_all()
            await keeper.close()
            await self.client_srv.close()
            self.client_srv = None
            await agent_srv.close()
            agent_srv = None
            await spawned.close()
            if not settings.get("system.quarantine"):
                await resumer.continue_interrupted("控制服务关闭")
            return 0
        finally:
            use_prompt_book(None)
            install(None)
            for t in background:
                t.cancel()
            if background:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(asyncio.gather(*background, return_exceptions=True), SHUTDOWN_WAIT_S)
            if conn_host is not None:
                with contextlib.suppress(Exception):
                    await conn_host.stop_all()
            fetch = getattr(self, "fetch", None)
            if fetch is not None:
                with contextlib.suppress(Exception):
                    await fetch.aclose()
            comp_api = getattr(self, "computer_api", None)
            if comp_api is not None and hasattr(comp_api, "aclose"):
                with contextlib.suppress(Exception):
                    await comp_api.aclose()
            keeper = getattr(self, "keeper", None)
            if keeper is not None:
                with contextlib.suppress(Exception):
                    await keeper.close()
            if self.client_srv is not None:
                with contextlib.suppress(Exception):
                    await self.client_srv.close()
                self.client_srv = None
            if agent_srv is not None:
                with contextlib.suppress(Exception):
                    await agent_srv.close()
            await spawned.close()
            if keychain is not None:
                with contextlib.suppress(Exception):
                    await keychain.aclose()
            conn.close()

    # ---- 阶段 1 的小件 ----

    @staticmethod
    async def _refresh_oauth_forever(oauth):
        from megent.harness.limits import OAUTH_REFRESH_EVERY_S
        while True:
            await asyncio.sleep(OAUTH_REFRESH_EVERY_S)
            try:
                await oauth.refresh_due()
            except Exception as exc:
                log_event(log, "connectors.oauth_refresh_failed", error_type=type(exc).__name__)

    @staticmethod
    async def _skill_housekeeping_forever(exporter, importer):
        while True:
            try:
                exporter.sweep_expired()
                exporter.guard.sweep()
                for oid in exporter.guard.announcements():
                    await exporter._notifier.announce(oid)
                # Resume durable drafts after a crash, without creating a second draft.
                for (did,) in exporter._conn.execute("SELECT id FROM skill_drafts WHERE status='making'").fetchall():
                    exporter.launch(did)
                cutoff = time.time() - 86400
                for iid, created in importer._conn.execute("SELECT id,created_at FROM skill_imports WHERE status IN ('done','cancelled','failed')").fetchall():
                    if datetime.fromisoformat(created).timestamp() < cutoff:
                        shutil.rmtree(importer._paths.skill_staging_dir / iid, ignore_errors=True)
            except Exception as exc:
                log_event(log, "skills.housekeeping_failed", error_type=type(exc).__name__)
            await asyncio.sleep(3600)

    @staticmethod
    async def _computer_housekeeping_forever(hold, takeover, downloads, check, settings, on_failed) -> None:
        last_checked_day: str | None = None
        while True:
            await asyncio.sleep(60)
            try:
                for tid, ev in await hold.reap():
                    if ev == "takeover_expired":
                        await takeover.expire(tid)
                downloads.sweep()
                if settings.get("computer.enabled"):
                    now = datetime.now()
                    day = now.strftime("%Y-%m-%d")
                    if now.hour >= COMPUTER_CHECK_HOUR and last_checked_day != day:
                        last_checked_day = day
                        problems = await check.full()
                        if problems:
                            settings.set("computer.enabled", False)
                            await hold.force_release()
                            await on_failed(problems)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_event(log, "computer.housekeeping_failed", error_type=type(exc).__name__)

    @staticmethod
    async def _sweep_executors_forever(*executors) -> None:
        while True:
            await asyncio.sleep(SEND_RETRY_EVERY_S)
            for ex in executors:
                try:
                    await ex.sweep()
                except Exception as exc:
                    log_event(log, "executor.sweep_failed", kind=getattr(ex, "kind", "?"), error_type=type(exc).__name__)

    @staticmethod
    async def _reap_connectors_forever(host: ConnectorHost) -> None:
        while True:
            await asyncio.sleep(60.0)
            try:
                await host.reap_idle()
            except Exception as exc:
                log_event(log, "connectors.reap_failed", error_type=type(exc).__name__)

    @staticmethod
    async def _observe_habits(observer: HabitObserver) -> None:
        while True:
            try:
                if not observer.settings.get("system.quarantine"):
                    await observer.run_once()
            except Exception as exc:
                log_event(log, "habits.observe_failed", error_type=type(exc).__name__)
            await asyncio.sleep(HABIT_OBSERVE_EVERY_S)

    @staticmethod
    async def _daily_habit_cards(cards: HabitCards, settings: Settings) -> None:
        rule = {"type": "daily", "time": HABIT_CARD_TIME}
        while True:
            zone = local_tz()
            now = datetime.now(zone)
            due = next_due(rule, now)
            await asyncio.sleep(max(0, due.timestamp() - now.timestamp()))
            now = datetime.now(zone)
            if now.timestamp() < due.timestamp():
                continue
            while (end := quiet_end(settings, now)) is not None:
                await asyncio.sleep(max(0, end.timestamp() - now.timestamp()))
                now = datetime.now(zone)
            if settings.get("system.quarantine") or settings.get("system.paused_all"):
                continue
            # Persist the local date before issuing any cards so a restart cannot emit a second batch.
            marker = f"daily_habit_cards:{now.date().isoformat()}"
            if not cards.conn.execute("INSERT OR IGNORE INTO migration_tasks(name) VALUES (?)", (marker,)).rowcount:
                continue
            try:
                await cards.run_once()
            except Exception as exc:
                log_event(log, "habits.daily_cards_failed", error_type=type(exc).__name__)

    async def _local_recovery(self, conn, forgetter, index, settings, notifier, *,
                              cards=None, weekly_forget=None, skill_guard=None) -> None:
        """第 6a 步：上次恢复快照没做完的补完；点了"忘掉"没做完的补做；按忘掉清单再核一遍。
        只动本地数据库和文件。哪一步出错，就进隔离（system.quarantine）：不开放任务、导入和"复制我"，
        忘掉的东西不会因此回来；下次启动时 finish_quarantine 再补一遍。"""
        try:
            finish_quarantine(conn, forgetter, index, settings)
            await forgetter.run_pending(notifier, strict=True)
            if cards is not None and weekly_forget is not None:
                voided = weekly_forget.voided_cards()
                if voided:
                    await cards.announce_void(voided)
            forgetter.reapply()
            forgetter.cleanup_exports()
            if skill_guard is not None:
                skill_guard.sweep()
                for oid in skill_guard.announcements():
                    await notifier.announce(oid)
        except Exception as e:      # CancelledError 不是 Exception
            log_event(log, "service.local_recovery_failed", error_type=type(e).__name__)
            with contextlib.suppress(Exception):
                settings.set("system.quarantine", True)

    def _review_citing(self, material_id: str) -> None:
        """MaterialStore 的 on_replaced：材料换了正文不同的新版本，引用旧版本的记录改成待复核（Task 6）。"""
        for rid in self.memory.citing_material(material_id):
            try:
                rec = self.memory.get(rid)
                if rec.status in SEARCHABLE:
                    self.memory.set_status(f"replaced:{material_id}:{rid}", rid, rec.version, RecordStatus.REVIEW,
                                           "material_replaced")
            except Exception as e:  # 一条改不了不挡其余的；回调在材料提交之后，不能让导入失败
                log_event(log, "service.review_mark_failed", record_id=rid, error_type=type(e).__name__)

    def _parse_one_factory(self, paths: Paths, settings, registry: ProcRegistry):
        """通读回改、"复制我"传的单个文件：每次用一个 rv_<8 位十六进制> 的本机解析沙箱，起、解析一份、停。"""
        async def parse_one(path: Path) -> Parsed | ParseFailed:
            rid = "rv_" + secrets.token_hex(4)
            runner = make_parse_runner(paths, settings, registry, rid)
            stopped = False
            try:
                await runner.start()
                return await runner.parse(path, path.suffix.lower().lstrip(".") or "bin")
            except SandboxUnavailable:
                log_event(log, "parse_one.sandbox_unavailable", runner=rid)
                return ParseFailed("sandbox unavailable")
            finally:
                stopped = await confirm_within(runner.stop(), PARSE_STOP_S, "parse_one.stop")
                if stopped:
                    shutil.rmtree(paths.tasks_root / rid, ignore_errors=True)
                else:                       # 没确认停下：交给"停"的重试循环，每 10 秒再清
                    self.stop_ctl.adopt(rid, None, runner.sandbox)
        return parse_one

    @staticmethod
    async def _copyme_idle(copyme) -> None:
        """启动时先看一次"复制我"是不是已经 10 分钟没人说话（结束要写小结、可能调模型，所以在后台），再定时看。"""
        try:
            await copyme.idle_check()
        except Exception as e:
            log_event(log, "copyme.idle_error", error_type=type(e).__name__)
        await copyme.run_idle_forever()

    @staticmethod
    async def _resume_import(pipeline) -> None:
        """只跑一次：上次没做完的导入接着做。隔离中不做。"""
        try:
            await pipeline.resume()
        except Exception as e:
            log_event(log, "import.resume_failed", error_type=type(e).__name__)

    async def on_channel_change(self, name: str, what: str) -> None:
        """飞书相关设置一改，客户端接口（Task 29）就调这里；只有这一个入口。"""
        if name != "feishu":
            return
        if what == "enabled":
            if self.settings.get("channels.feishu.enabled"):
                await self.keeper.ensure()
            else:
                await self.keeper.drop()
                self.outbox_store.void_channel("feishu", "channel_disabled")
        elif what in ("app_id", "app_secret"):
            await self.keeper.reconfigure()

    @staticmethod
    async def _wait_for_stop(stop_event: asyncio.Event) -> None:
        loop = asyncio.get_running_loop()
        installed = False
        try:
            loop.add_signal_handler(signal.SIGTERM, stop_event.set)
            installed = True
        except (NotImplementedError, RuntimeError, ValueError):
            pass
        try:
            await stop_event.wait()
        finally:
            if installed:
                loop.remove_signal_handler(signal.SIGTERM)
