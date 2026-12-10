# tests/computer/conftest.py
import pytest

from megent.computer.hold import ComputerHold
from megent.drawers import Drawer
from megent.tasks.store import TaskState as S
from tests.computer.fakes import FakeComputer


@pytest.fixture
def hold_env(conn, settings, tasks, history):
    settings.set("computer.enabled", True)
    clock = {"t": 1_800_000_000.0}
    api = FakeComputer()
    hold = ComputerHold(conn, settings, api, tasks, clock=lambda: clock["t"])

    def task(title):
        t = tasks.create(history.new_session(title), title, "client", drawer=Drawer.WORK, prompt_version="stage4-1")
        tasks.transition(t.id, S.RUNNING, "s")
        return t.id

    return hold, api, clock, task


@pytest.fixture
def tools_env(conn, settings, tasks, history, home):
    from megent.computer.api import Element, Window
    from megent.computer.browser import BrowserInstances
    from megent.computer.downloads import DownloadLedger, place_in_workdir
    from megent.computer.tools import ComputerTools

    settings.set("computer.enabled", True)
    settings.set("models.providers", [{"id": "an", "kind": "anthropic", "context_size": 200000}])
    settings.set("models.slots", {"work": {"provider": "an", "model": "claude-x"},
                                  "background": None, "screen": None})
    api = FakeComputer()
    hold = ComputerHold(conn, settings, api, tasks, clock=lambda: 10.0)
    browser = BrowserInstances(home, settings, api)
    browser.ensure_dirs()
    downloads = DownloadLedger(conn, home, hold, birth=lambda path: 11.0)
    work = home.home / "fixture-work"
    work.mkdir()
    paused = []

    async def fetch_into(task_id, name, src):
        return place_in_workdir(work, "from_computer", name, src,
                                expected_identity=downloads.source_identity(task_id, name, src))

    async def pause_task(task_id, reason):
        paused.append(reason)

    tools = ComputerTools(conn, settings, api, hold, browser, downloads, tasks, fetch_into, pause_task)
    task = tasks.create(history.new_session("x"), "下账单", "client", drawer=Drawer.WORK, prompt_version="stage4-1")
    tasks.transition(task.id, S.RUNNING, "test")
    chrome = "com.google.Chrome"
    browser._process_reader = lambda pid: ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                                           [f"--user-data-dir={home.browser_dir('work')}"]) if pid == 100 else None
    api.windows_list = [
        Window(1, 100, chrome, "账单", "normal", 0, 0, 1440, 900, 1),
        Window(2, 200, chrome, "私人", "normal", 1000, 0, 440, 900, 0),
    ]
    api.elements_by_window = {
        1: [Element("link", "下载账单", 100, 100, 100, 20, 1),
            Element("button", "提交", 400, 300, 120, 40, 1)],
        2: [Element("statictext", "私人邮件内容", 1100, 100, 200, 20, 2)],
    }
    api.urls = {1: "https://shop.example/"}
    return tools, api, hold, downloads, tasks.issue_lease(task.id), tasks.config(task.id), work, paused, home

# tests/computer/conftest.py 里加
import asyncio
from megent.computer.approve import ComputerActExecutor, ComputerCtx, ComputerUploadExecutor, prepare_act, prepare_upload
from tests.fakes import ThroughGateway


@pytest.fixture
async def ap(tools_env, conn, settings, tasks, home):
    tools, api, hold, downloads, lease, cfg, written, paused, _ = tools_env
    from megent.cards import CardService
    from megent.harness.actions import ActionLedger
    from megent.harness.approvals import ApprovalStore
    from megent.harness.payloads import Payloads
    from megent.outbox import Notifier
    pushed = []
    async def push(kind, data):
        pushed.append((kind, data))
    notifier = Notifier(conn, lambda: [], push)
    cards = CardService(conn, notifier, push)
    ledger = ActionLedger(conn)
    approvals = ApprovalStore(conn, settings, ledger, Payloads(home))
    ctx = ComputerCtx(conn, settings, ledger, approvals, cards, notifier, approvals._payloads, home, api, hold, tools)
    humans = []
    async def on_human(tid):
        humans.append(tid)
    act_ex, up_ex = ComputerActExecutor(ctx, on_human), ComputerUploadExecutor(ctx, on_human)
    act_ex.register(cards); up_ex.register(cards)

    class Out:
        async def prepare_act(self, lease, cfg, args, rid): return await prepare_act(ctx, lease, cfg, args, rid)
        async def prepare_upload(self, lease, cfg, args, rid): return await prepare_upload(ctx, lease, cfg, args, rid)
    out = ThroughGateway(Out(), conn, tasks, notifier, methods=("prepare_act", "prepare_upload"))
    from dataclasses import replace
    api.windows_list = [replace(w, process_start=str(w.pid)) for w in api.windows_list]
    frame = await tools.screenshot(lease, cfg, {}, 1)
    frame.on_blocks_delivered()
    return out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans


async def settle():
    for _ in range(30):
        await asyncio.sleep(0)


async def prep_submit(o):
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = o
    return await out.prepare_act(lease, cfg, {"action": "click", "x": 409, "y": 284, "reason": "提交报销单",
                                              "plan_step": 1}, 7)
