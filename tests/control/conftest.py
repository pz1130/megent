import asyncio
import contextlib
from types import SimpleNamespace
import pytest
from megent.models.gateway import ModelGateway
from megent.tools.gateway import ToolGateway
from megent.control.supervisor import Supervisor, AgentAuthorizer
from megent.harness.turns import TurnControl
from megent.control.agent_api import AgentApi, AGENT_ALLOWED
from megent.control.runner import TaskRunner
from megent.control.intake import Intake, InboundMessage
from megent.control.service import ControlService, ServiceDeps
from megent.outbox import Notifier
from megent.rpc.server import RpcServer
from tests.fakes import ScriptedModel, FakeKeychain, FakeRegistry, FakeTaskSandbox


@pytest.fixture
def running_service_factory(home):
    """Start the service and wait for its listeners and workers before yielding it."""
    @contextlib.asynccontextmanager
    async def make(**deps):
        deps.setdefault("keychain", FakeKeychain())
        svc = ControlService(home, ServiceDeps(**deps))
        stop = asyncio.Event()
        task = asyncio.create_task(svc.run(stop))
        started = asyncio.create_task(svc.started.wait())
        await asyncio.wait({task, started}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        if not started.done():
            started.cancel()
            if task.done():
                raise AssertionError(f"service exited during startup: {task.result()!r}")
            stop.set(); await asyncio.wait_for(task, 10)
            raise AssertionError("service did not start in 10 s")
        try:
            yield svc
        finally:
            stop.set()
            assert await asyncio.wait_for(task, 10) == 0
    return make

@pytest.fixture
async def stack(home, conn, history, tasks, settings):
    settings.set("models.providers", [{"id": "anthropic", "kind": "anthropic", "context_size": 100000, "base_url": None}])
    settings.set("models.slots", {"work": {"provider": "anthropic", "model": "m1"}, "background": None, "screen": None})
    model = ScriptedModel()
    model_gw = ModelGateway(tasks, history, settings, FakeKeychain({"model:anthropic": "k" * 20}),
                            model_factory=lambda cfg, name, key, **kwargs: model, sleep=lambda s: asyncio.sleep(0))
    registry = FakeRegistry(); sandboxes_made = []
    fail_sandbox, slow_sandbox, sandbox_stop_fails = {"v": False}, {"s": 0.0}, {"v": False}
    sandbox_stop_hangs = {"v": False}
    def sandbox_factory(tid, gen, workdir):
        sb = FakeTaskSandbox(tid, gen, workdir, fail=fail_sandbox["v"], start_delay=slow_sandbox["s"],
                             stop_fails=sandbox_stop_fails["v"], stop_hangs=sandbox_stop_hangs["v"])
        sandboxes_made.append(sb); return sb
    outgoing = []
    async def push(method, params):
        if method == "chat.appended": outgoing.append(params["item"])
    notifier = Notifier(conn, lambda: [], push)
    sup = Supervisor(home)
    runner_ref = {}
    tool_gw = ToolGateway(tasks, history, registry, lambda tid: runner_ref["r"].sandbox_for(tid),
                          notifier=notifier)
    api = AgentApi(tasks, model_gw, tool_gw, sup, TurnControl(tasks, history))
    srv = RpcServer(home.agent_socket, api.handlers(), AgentAuthorizer(sup), AGENT_ALLOWED); await srv.start()
    runner = TaskRunner(home, tasks, history, settings, sup, sandbox_factory, registry, notifier, api,
                        sandbox_stop_timeout_s=0.5)
    runner_ref["r"] = runner
    wakeup = asyncio.Event()
    async def stop_all(via, request_id=None): pass
    intake = Intake(conn, home, tasks, history, stop_all, wakeup.set)
    async def submit(text, sent_at=None):
        import time, uuid
        r = await intake.handle(InboundMessage("client", uuid.uuid4().hex, text, sent_at or time.time(), [], None))
        return tasks.get(r.task_id)
    yield SimpleNamespace(model=model, settings=settings, registry=registry, runner=runner, tasks=tasks, history=history,
                          outgoing=outgoing, sandboxes=sandboxes_made, fail_sandbox=fail_sandbox,
                          slow_sandbox=slow_sandbox, sandbox_stop_fails=sandbox_stop_fails,
                          sandbox_stop_hangs=sandbox_stop_hangs, submit=submit,
                          api=api, model_gw=model_gw, supervisor=sup, notifier=notifier, wakeup=wakeup, conn=conn,
                          intake=intake)
    await srv.close()


# ---- 阶段 2 的做法（Task 9）：Plan、Ask、Deliver 三个工具和两个结束钩子都接上 ----
from megent.cards import CardService
from megent.harness.ask import AskService
from megent.harness.calls import StepGate, ToolCallLog
from megent.harness.deliver import DeliverService, Footer
from megent.harness.install import Installer
from megent.harness.plan import PlanStore, PlanTool
from megent.harness.progress import ProgressReporter
from megent.harness.turns import TurnControl
from megent.tools.service_tools import ServiceTools

HARNESS2_GROUPS = ["files_and_shell", "memory", "plan", "ask", "deliver", "install"]

@pytest.fixture
async def harness2(stack, conn, tasks, history, home, monkeypatch):
    import megent.prompts as prompts
    if "stage2-1" not in prompts._FILES:          # stage2_system.md 是 Task 21 才加的：在那之前借阶段 1 的提示
        monkeypatch.setitem(prompts._FILES, "stage2-1", "stage1_system.md")
    calls = ToolCallLog(conn)
    gate = StepGate(tasks)
    stack.model_gw._gate = gate
    service = ServiceTools(recall=None)
    tool_gw = stack.api.tool_gw
    tool_gw._service, tool_gw._calls, tool_gw._gate = service, calls, gate
    async def push(m, p): pass
    cards = CardService(conn, stack.notifier, push)
    plans = PlanStore(conn)
    install = Installer(conn, home, plans, stack.runner.sandbox_for, redactor=history.redactor)
    stack.runner._installer = install
    progress = ProgressReporter(conn, tasks, plans, stack.notifier, extra_lines=[install.report_line])
    ask = AskService(conn, tasks, history, cards, plans, wake=stack.wakeup.set)
    footer = Footer(conn)
    footer.extra.append(install.report_line)
    deliver = DeliverService(conn, tasks, history, calls, stack.notifier, home, ask, footer, wake=stack.wakeup.set)
    service.register("Plan", PlanTool(plans, progress))
    service.register("InstallPackages", install.tool)
    service.register("Ask", ask.tool)
    service.register("Deliver", deliver.tool)
    turns: TurnControl = stack.api.turns
    turns.add_step_hook(ask.step_hook)
    turns.add_end_hook(ask.end_hook)
    turns.add_end_hook(deliver.end_hook)
    async def submit(text):
        t = await stack.submit(text)
        conn.execute("UPDATE tasks SET prompt_version='stage2-1', open_groups=? WHERE id=?",
                     (__import__("json").dumps(HARNESS2_GROUPS), t.id))
        return tasks.get(t.id)
    stack.calls, stack.cards, stack.plans, stack.ask, stack.deliver = calls, cards, plans, ask, deliver
    yield SimpleNamespace(**{**vars(stack), "submit": submit})

@pytest.fixture
async def harness2_notes(harness2, conn, tasks, redactor):
    import json
    from megent.notes.store import NoteStore
    from megent.notes.tool import NoteTool

    h = harness2
    notes = NoteStore(conn, redactor, h.calls)
    h.api.tool_gw._service.register("Note", NoteTool(notes))
    h.deliver._footer.notes_written = notes.written_in

    async def submit(text):
        task = await h.submit(text)
        conn.execute("UPDATE tasks SET open_groups=? WHERE id=?",
                     (json.dumps([*HARNESS2_GROUPS, "notes"]), task.id))
        return tasks.get(task.id)

    yield SimpleNamespace(**{**vars(h), "notes": notes, "submit": submit})

# Stage-two conversation routing stack.
import time
import uuid
from megent.control.router import MessageRouter
from megent.harness.inbox import Inbox
from megent.memory.worker import Summaries
from tests.fakes import FakeBg

@pytest.fixture
async def harness2_inbox(harness2, conn, tasks, history, home, settings, memory):
    from megent.control.commands import HarnessCommands
    from megent.harness.route import TaskRouter
    h = harness2
    inbox = Inbox(conn, tasks, history, h.notifier, home, wake=h.wakeup.set)
    h.api.turns._step_hooks.insert(0, inbox.step_hook)
    h.api.turns._end_hooks.insert(0, inbox.end_hook)
    h.runner.inbox = inbox
    bg = FakeBg([])
    task_router = TaskRouter(conn, tasks, history, h.cards, bg, h.notifier)
    stub = SimpleNamespace(active=lambda: False, session_id=lambda: None, has_open_draft=lambda: False,
                           pending_tell=lambda: False)
    async def push(m, p): pass
    router = MessageRouter(conn, settings=settings, notifier=h.notifier, cards=h.cards, history=history,
                           tasks=tasks, copyme=stub, review=stub, noted=stub, forgetter=stub,
                           summaries=Summaries(conn), profile=stub, exam=stub, memory=memory, push=push)
    commands = HarnessCommands(conn, tasks=tasks, history=history, notifier=h.notifier, cards=h.cards,
                               inbox=inbox, task_router=task_router)
    from megent.control.stop import StopController
    from megent.harness.pause import PauseService
    pause = PauseService(conn, tasks, settings, h.notifier, wake=h.wakeup.set)
    commands.pause = pause
    commands.stop = StopController(tasks, h.runner, h.supervisor, h.cards, h.notifier, model_gw=h.model_gw)
    commands.stop.inbox = inbox
    from megent.harness.snapshots import FileSnapshots
    snapshots = FileSnapshots(conn, home)
    commands.snapshots = snapshots
    router.add_commands(commands)
    intake = Intake(conn, home, tasks, history, h.intake._stop_all, h.wakeup.set, push=h.notifier.push,
                    router=router, task_router=task_router, inbox=inbox)     # push：推送才进得了 h.outgoing
    async def say(text, reply_to=None, task_id=None, new=False):
        return await intake.handle(InboundMessage("client" if new else "feishu", uuid.uuid4().hex, text, time.time(),
                                                  [], reply_to, page_task=task_id, force_new=new))
    # submit 照 harness2 的走法直接建任务（不经五步），免得前一个任务还在排队时新活被归进去
    yield SimpleNamespace(**{**vars(h), "inbox": inbox, "bg": bg, "task_router": task_router, "router": router,
                             "pause": pause, "commands": commands, "intake": intake, "say": say,
                             "snapshots": snapshots})


@pytest.fixture
async def harness2_habits(harness2_inbox, conn, memory, history):
    """Task 30 的夹具：harness2_inbox 加上召回（带习惯）、编号清单、记忆。"""
    from megent.habits.apply import HabitApplier
    from megent.harness.lists import NumberedLists
    from megent.history.search import HistorySearch
    from megent.memory.recall import Recall
    h = harness2_inbox
    recall = Recall(conn, memory, HistorySearch(conn), None, history)
    recall.habits = HabitApplier(conn, memory)
    h.commands.recall, h.commands.lists, h.commands.memory = recall, NumberedLists(conn), memory
    yield SimpleNamespace(**{**vars(h), "recall": recall})


@pytest.fixture
async def api3(harness2_habits, conn, settings, home, tasks, redactor):
    from megent.control.client_api import ClientApi
    from megent.control.health import HealthView
    from megent.harness.budget import Budget
    from megent.keychain import KnownSecrets
    from megent.notes.store import NoteStore
    from megent.outbox import OutboxStore
    from megent.rpc.server import Principal
    from megent.schedules.store import ScheduleStore
    from tests.fakes import FakeKeychain

    from megent.prompts.book import PromptBook
    from megent.eval.rollout import Rollouts
    from tests.eval.test_rollout import FakeExam
    h = harness2_habits
    pushed = []

    async def push(m, p):
        pushed.append((m, p))

    async def stop_all(via, request_id=None):
        pass

    async def toggle(ch, what):
        pass

    budget = Budget(conn, settings)
    notes = NoteStore(conn, redactor, h.calls)
    schedules = ScheduleStore(conn, settings, h.cards, h.notifier, budget, tasks)
    health = HealthView(
        lambda: [],
        type("M", (), {"health_problem": lambda self: None})(),
        OutboxStore(conn),
        lambda: [],
        extra=[],
        settings=settings,
    )
    prompt_book = PromptBook(conn, settings)
    api = ClientApi(
        conn, settings, FakeKeychain(), h.cards, h.notifier, h.intake, stop_all, health, lambda: None,
        toggle, KnownSecrets(), push=push, recheck=lambda: None,
        pause=h.pause, budget=budget, snapshots=h.snapshots,
        notes=notes, schedules=schedules, plans=h.plans, calls=h.calls,
        stop_task=h.commands.stop.stop_task,
        prompts=prompt_book,
        rollouts=Rollouts(conn, settings, FakeExam(settings, {}), budget, h.cards, h.notifier, book=prompt_book),
    )
    handlers = api.handlers()
    principal = Principal(kind="client", pid=1)

    async def call(method, params=None):
        return await handlers[method](principal, params or {})

    yield SimpleNamespace(
        **{**vars(h), "call": call, "api": api, "settings": settings, "budget": budget,
           "notes": notes, "schedules": schedules, "pushed": pushed}
    )


class _FakeLetGoProfiler:
    def __init__(self):
        self.profiles = {}

    def get(self, task_id):
        return self.profiles.get(task_id)

    async def ensure_id(self, task_id):
        return self.profiles.get(task_id)


class _FakeConnectorHost:
    async def list_functions(self, connector_id):
        return []

    async def stop(self, connector_id):
        pass


@pytest.fixture
async def api5(harness2_habits, conn, settings, home, tasks, memory, redactor):
    from megent.connectors.cards import ConnectorCards
    from megent.connectors.store import ConnectorStore
    from megent.control.client_api import ClientApi
    from megent.control.health import HealthView
    from megent.control.ledger_view import LedgerView
    from megent.eval.rollout import Rollouts
    from megent.harness.actions import ActionLedger
    from megent.harness.approvals import ApprovalStore
    from megent.harness.budget import Budget
    from megent.harness.letgo import LetGo
    from megent.harness.payloads import Payloads
    from megent.keychain import KnownSecrets
    from megent.notes.store import NoteStore
    from megent.outbox import OutboxStore
    from megent.prompts.book import PromptBook
    from megent.rpc.server import Principal
    from megent.schedules.store import ScheduleStore
    from megent.weekly.changes import TidyChanges
    from megent.weekly.summary import WeeklySummary
    from tests.eval.test_rollout import FakeExam
    from tests.fakes import FakeKeychain

    h = harness2_habits
    pushed = []

    async def push(m, p):
        pushed.append((m, p))

    async def stop_all(via, request_id=None):
        pass

    async def toggle(ch, what):
        pass

    kc = FakeKeychain()
    known = KnownSecrets()
    budget = Budget(conn, settings)
    notes = NoteStore(conn, redactor, h.calls)
    schedules = ScheduleStore(conn, settings, h.cards, h.notifier, budget, tasks)
    health = HealthView(
        lambda: [],
        type("M", (), {"health_problem": lambda self: None})(),
        OutboxStore(conn),
        lambda: [],
        extra=[],
        settings=settings,
    )
    prompt_book = PromptBook(conn, settings)
    ledger = ActionLedger(conn)
    payloads = Payloads(home)
    approvals = ApprovalStore(conn, settings, ledger, payloads)
    ledger_view = LedgerView(conn, ledger)
    profiler = _FakeLetGoProfiler()
    letgo = LetGo(conn, tasks, profiler, h.cards, h.notifier, approvals)
    letgo.register(h.cards)
    connectors = ConnectorStore(conn)
    conn_host = _FakeConnectorHost()
    connector_cards = ConnectorCards(conn, connectors, conn_host, kc, h.cards, h.notifier, approvals)
    connector_cards.register(h.cards)
    tidy_changes = TidyChanges(conn, memory, notes)
    weekly = WeeklySummary(conn, h.cards, h.notifier, tidy_changes)

    api = ClientApi(
        conn, settings, kc, h.cards, h.notifier, h.intake, stop_all, health, lambda: None,
        toggle, known, push=push, recheck=lambda: None,
        pause=h.pause, budget=budget, snapshots=h.snapshots,
        notes=notes, schedules=schedules, plans=h.plans, calls=h.calls,
        stop_task=h.commands.stop.stop_task,
        prompts=prompt_book,
        rollouts=Rollouts(conn, settings, FakeExam(settings, {}), budget, h.cards, h.notifier, book=prompt_book),
        approvals=approvals,
        ledger_view=ledger_view,
        letgo=letgo,
        connectors=connectors,
        connector_cards=connector_cards,
        weekly=weekly,
        tidy_changes=tidy_changes,
    )
    handlers = api.handlers()
    principal = Principal(kind="client", pid=1)

    async def call(method, params=None):
        return await handlers[method](principal, params or {})

    yield SimpleNamespace(
        **{
            **vars(h),
            "call": call,
            "api": api,
            "settings": settings,
            "budget": budget,
            "notes": notes,
            "schedules": schedules,
            "pushed": pushed,
            "keychain": kc,
            "ledger": ledger,
            "payloads": payloads,
            "approvals": approvals,
            "ledger_view": ledger_view,
            "letgo": letgo,
            "connectors": connectors,
            "connector_cards": connector_cards,
            "tidy_changes": tidy_changes,
            "weekly": weekly,
        }
    )


@pytest.fixture
async def api8(no_agent_listener, api5, conn, settings, home):
    import httpx
    from megent.connectors.admin import ConnectorAdmin
    from megent.connectors.oauth import OAuthFlows
    from megent.connectors.paste import PasteBook
    from megent.connectors.registry import RegistryEntry
    from megent.keychain import KnownSecrets
    from megent.net.fetch import SafeFetch
    from tests.connectors.fake_remote import FakeRemote

    h = api5
    fake_remote = FakeRemote("json")

    async def resolve(host, port):
        return ["93.184.216.34"]

    fetch = SafeFetch(resolver=resolve, transport=httpx.MockTransport(fake_remote.handler))
    entry = RegistryEntry(
        name="io.github/everything",
        title="everything",
        description="demo",
        version="1.0.0",
        source="npm",
        package="@modelcontextprotocol/server-everything",
        env=[],
    )

    class _FakeReg:
        async def search(self, query):
            return [entry]

        async def get(self, name, version=None):
            return entry if name == entry.name else None

    conn_host = _FakeConnectorHost()
    known = h.api.known
    oauth = OAuthFlows(conn, h.connectors, h.keychain, settings, known, fetch)
    admin = ConnectorAdmin(
        conn,
        h.connectors,
        h.approvals,
        h.cards,
        host=conn_host,
        connector_cards=h.connector_cards,
        settings=settings,
        fetch=fetch,
        keychain=h.keychain,
        known=known,
        oauth=oauth,
        registry=_FakeReg(),
    )
    from megent.skills.store import SkillStore
    from megent.skills.importer import SkillImporter
    from megent.skills.export import SkillExporter
    from tests.fakes import FakeBg
    h.api.skills = SkillStore(conn, home)
    h.api.skill_importer = SkillImporter(conn, home, h.api.skills, fetch, FakeBg([{"intro":"intro","needs":[],"suspicious":[]}]), settings)
    h.api.skill_exporter = SkillExporter(conn, home, h.history, h.tasks, h.api.plans, h.notes, h.recall,
                                         None, FakeBg(), h.api.notifier, file_text=None, settings=settings,
                                         redactor=h.history.redactor, store=h.api.skills, autostart=False)
    h.api.connector_admin = admin
    h.api.oauth = oauth
    h.api.pastes = PasteBook()
    h.api.registry = _FakeReg()
    h.api.fetch = fetch
    yield SimpleNamespace(**{**vars(h), "connector_admin": admin, "oauth": oauth, "fetch": fetch})
