# tests/control/test_service.py
import asyncio, os, subprocess, sys
from megent.control.service import InstanceLock, ControlService, ServiceDeps
from tests.fakes import FakeKeychain

def test_second_instance_exits_without_opening_db(home):
    first = InstanceLock(home.lock_file); assert first.acquire()
    r = subprocess.run([sys.executable, "-m", "megent.cli", "run"],
                       env={**os.environ, "MEGENT_HOME": str(home.home)}, capture_output=True, timeout=30)
    assert r.returncode == 2 and not home.db.exists()
    first.release()

def test_is_held(home):
    assert InstanceLock.is_held(home.lock_file) is False
    l = InstanceLock(home.lock_file); l.acquire()
    assert InstanceLock.is_held(home.lock_file) is True
    l.release()

async def test_startup_runs_janitor_and_shuts_down_cleanly(home):
    svc = ControlService(home, ServiceDeps(keychain=FakeKeychain()))
    stop = asyncio.Event()
    task = asyncio.create_task(svc.run(stop))
    for _ in range(100):
        if home.agent_socket.exists(): break
        await asyncio.sleep(0.05)
    assert svc.startup_clean is True and svc.proc_registry.unclean() == set()
    stop.set()
    assert await asyncio.wait_for(task, 10) == 0
    assert InstanceLock.is_held(home.lock_file) is False

async def test_startup_continues_tasks_left_running_by_a_crash(home):
    from megent.db import connect, migrate
    from megent.history.store import HistoryStore
    from megent.secrets.redact import Redactor
    from megent.tasks.store import TaskStore, TaskState
    from megent.settings import Settings
    c = connect(home.db); migrate(c)                          # 模拟上次被 kill -9 时留下的数据
    h = HistoryStore(c, Redactor()); ts = TaskStore(c)
    t = ts.create(h.new_session("x"), "做到一半", "client"); ts.transition(t.id, TaskState.RUNNING, "start")
    Settings(c).set("channels.feishu.enabled", True)          # 飞书开着，但这次启动它起不来（没有 App Secret）
    c.close()
    svc = ControlService(home, ServiceDeps(keychain=FakeKeychain()))
    stop = asyncio.Event()
    task = asyncio.create_task(svc.run(stop))
    for _ in range(100):
        if home.agent_socket.exists(): break
        await asyncio.sleep(0.05)
    stop.set(); await asyncio.wait_for(task, 10)
    c = connect(home.db)
    # 阶段 2：不再记成"没做完"，回到排队并在历史里留恢复说明（之后调度器可能已经接着做了）
    assert c.execute("SELECT count(*) FROM task_events WHERE task_id=? AND from_state IN ('running', 'verifying') "
                     "AND to_state='queued' AND reason='resume'", (t.id,)).fetchone()[0] >= 1
    assert c.execute("SELECT count(*) FROM entries WHERE kind='system_note' AND session_id=?",
                     (t.session_id,)).fetchone()[0] >= 1
    assert c.execute("SELECT count(*) FROM outgoing WHERE task_id=? AND body LIKE '%task.failed%'",
                     (t.id,)).fetchone()[0] == 0

async def test_startup_applies_saved_language(home):
    import json
    from megent.db import connect, migrate
    from megent.history.store import HistoryStore
    from megent.i18n import set_default_lang, t as tr
    from megent.secrets.redact import Redactor
    from megent.settings import Settings
    from megent.tasks.store import TaskStore, TaskState
    c = connect(home.db); migrate(c)
    Settings(c).set("ui.language", "en")                      # Alex 上次选了 English
    ts = TaskStore(c); t = ts.create(HistoryStore(c, Redactor()).new_session("x"), "half done", "client")
    ts.transition(t.id, TaskState.RUNNING, "start"); c.close()
    set_default_lang("zh-Hans")                               # 新进程的默认值
    try:
        svc = ControlService(home, ServiceDeps(keychain=FakeKeychain()))
        stop = asyncio.Event(); task = asyncio.create_task(svc.run(stop))
        for _ in range(100):
            if home.agent_socket.exists(): break
            await asyncio.sleep(0.05)
        assert tr("health.ok") == "All good"                   # 启动后程序自己说的话是英文
        stop.set(); await asyncio.wait_for(task, 10)
        c = connect(home.db)
        assert c.execute("SELECT count(*) FROM task_events WHERE task_id=? AND from_state IN ('running', 'verifying') "
                         "AND to_state='queued' AND reason='resume'", (t.id,)).fetchone()[0] >= 1
        assert c.execute("SELECT count(*) FROM entries WHERE kind='system_note' AND session_id=?",
                         (t.session_id,)).fetchone()[0] >= 1             # 恢复说明在历史里
    finally:
        set_default_lang("zh-Hans")

async def test_feishu_kept_by_service_and_switched_off(home):
    """执行 Task 27 时加的：飞书由 ChannelKeeper 管——启动时起来；设置里关掉就拆掉并作废待发的；关闭时拆掉。"""
    import threading
    from megent.control.service import FeishuRuntime
    from megent.outbox import OutgoingKind
    events = []
    class FakeChannel:
        def __init__(self):
            self._stop = threading.Event()
            self._thread = threading.Thread(target=self._stop.wait, daemon=True); self._thread.start()
        async def stop(self):
            self._stop.set(); self._thread.join(1); events.append("stopped"); return True
    async def build(svc):
        events.append("built")
        async def idle(): await asyncio.Event().wait()
        return FeishuRuntime(FakeChannel(), asyncio.create_task(idle()), asyncio.create_task(idle()))
    from megent.db import connect, migrate
    from megent.settings import Settings
    c = connect(home.db); migrate(c); Settings(c).set("channels.feishu.enabled", True); c.close()
    svc = ControlService(home, ServiceDeps(keychain=FakeKeychain(),
                                           channels_factory=build))
    stop = asyncio.Event(); task = asyncio.create_task(svc.run(stop))
    for _ in range(100):
        if home.agent_socket.exists(): break
        await asyncio.sleep(0.05)
    assert events == ["built"] and svc.keeper.channel is not None
    svc.notifier.enqueue(None, OutgoingKind.TEXT, {"text": "待发"})
    svc.settings.set("channels.feishu.enabled", False)
    await svc.on_channel_change("feishu", "enabled")
    assert events == ["built", "stopped"] and svc.keeper.channel is None
    assert svc.conn.execute("SELECT count(*) FROM outbox WHERE status='pending'").fetchone()[0] == 0
    svc.settings.set("channels.feishu.enabled", True)
    await svc.on_channel_change("feishu", "enabled")
    assert events[-1] == "built"
    stop.set(); assert await asyncio.wait_for(task, 10) == 0
    assert events[-1] == "stopped" and svc.keeper.channel is None

async def test_build_feishu_failure_after_start_stops_the_connection(home, conn, monkeypatch):
    """终审后加的：长连接起来以后、后面的步骤出错，要把刚起的长连接停掉，不能留着没人管。"""
    from types import SimpleNamespace
    from megent.channels.feishu import channel as chmod
    from megent.control import service as svcmod
    from megent.settings import Settings
    s = Settings(conn); s.set("channels.feishu.enabled", True); s.set("channels.feishu.app_id", "cli_x")
    events = []
    monkeypatch.setattr(chmod.FeishuChannel, "start", lambda self, loop: events.append("start"))
    async def stop(self, timeout_s=5.0): events.append("stop"); return True
    monkeypatch.setattr(chmod.FeishuChannel, "stop", stop)
    class Boom:
        def __init__(self, *a, **kw): raise RuntimeError("sender setup failed")
    monkeypatch.setattr(svcmod, "OutboxSender", Boom)
    service = _feishu_service(s, conn, home)
    import pytest
    with pytest.raises(RuntimeError):
        await svcmod.build_feishu(service)
    assert events == ["start", "stop"]

def _feishu_service(s, conn, home):
    from types import SimpleNamespace
    from megent.cards import CardService
    from megent.outbox import Notifier
    async def push(m, p): pass
    notifier = Notifier(conn, lambda: ["feishu"], push)
    return SimpleNamespace(settings=s, keychain=FakeKeychain({"feishu:app_secret": "s" * 20}), conn=conn,
                           intake=None, paths=home, cards=CardService(conn, notifier, push), outbox_store=None,
                           notifier=notifier, stop_ctl=SimpleNamespace(stop_all=None), tasks=None, menu_actions={})

async def test_build_feishu_voids_old_binding_cards_and_hands_binding_to_inbound(home, conn, monkeypatch):
    """Task 28：上次留下的绑定卡先作废；FeishuInbound 拿到的是一个 Binding。"""
    import pytest
    from megent.cards import CardOption
    from megent.channels.feishu import inbound as inmod
    from megent.channels.feishu.binding import Binding
    from megent.control import service as svcmod
    from megent.settings import Settings
    s = Settings(conn); s.set("channels.feishu.enabled", True); s.set("channels.feishu.app_id", "cli_x")
    service = _feishu_service(s, conn, home)
    old = await service.cards.create(None, "binding", {"text": "旧卡"}, [CardOption("yes", label="是我")], channels=[])
    got = {}
    class Stop(Exception): pass
    def fake_inbound(*a, **kw):
        got.update(kw); raise Stop()
    monkeypatch.setattr(inmod, "FeishuInbound", fake_inbound)
    with pytest.raises(Stop):
        await svcmod.build_feishu(service)
    assert not service.cards.is_open(old)
    assert isinstance(got["binding"], Binding)

def test_feishu_runtime_is_not_a_value_type():
    from megent.control.service import FeishuRuntime
    a, b = FeishuRuntime(None, None, None), FeishuRuntime(None, None, None)
    assert a != b

async def test_client_socket_and_client_wiring(home):
    """Task 29：client.sock 起来；推送经它发给客户端；钥匙串晚到的结果交给客户端接口补做；收尾时关掉。"""
    svc = ControlService(home, ServiceDeps(keychain=FakeKeychain()))
    stop = asyncio.Event(); task = asyncio.create_task(svc.run(stop))
    for _ in range(100):
        if home.client_socket.exists() and getattr(svc, "client_srv", None) is not None: break
        await asyncio.sleep(0.05)
    assert home.client_socket.exists()
    assert svc.keychain.on_late == svc.client_api.on_keychain_late
    sent = []
    async def notify(kinds, method, params): sent.append((kinds, method))
    svc.client_srv.notify = notify
    await svc.intake.handle(__import__("megent.control.intake", fromlist=["InboundMessage"]).InboundMessage(
        "client", "m1", "你好", 0.0))
    assert ({"client"}, "chat.appended") in sent                 # Intake 的推送也到客户端
    stop.set(); assert await asyncio.wait_for(task, 10) == 0
    assert svc.client_srv is None and not home.client_socket.exists()

async def test_selfcheck_runs_at_start_and_on_request(home):
    """Task 32：启动时跑一次自检，结果给首页；客户端存了设置、钥匙串从锁着恢复，都马上重跑。"""
    svc = ControlService(home, ServiceDeps(keychain=FakeKeychain()))
    stop = asyncio.Event(); task = asyncio.create_task(svc.run(stop))
    for _ in range(100):
        if svc.checks: break
        await asyncio.sleep(0.05)
    assert [c.name for c in svc.checks][-1] == "connectors_remote"
    runs = []
    real = svc.check_loop._run
    async def counting():
        runs.append(1); return await real()
    svc.check_loop._run = counting
    svc.client_api.recheck()                                  # 客户端存了设置
    await asyncio.sleep(0.3); assert len(runs) == 1
    await svc.keychain.on_recovered()                         # 钥匙串恢复：先补脱敏清单，再重跑
    await asyncio.sleep(0.3); assert len(runs) == 2
    stop.set(); assert await asyncio.wait_for(task, 10) == 0

async def test_one_failing_key_does_not_spin_the_selfcheck(home, monkeypatch):
    """Task 32 审阅：一个 key 一直读不出（Alex 点了"拒绝"）、另一个读得出时，读得出的那次被当成"钥匙串恢复"，
    恢复又叫自检重跑、重跑又读到那两个 key……一秒几千次。恢复的处理要有最短间隔。"""
    from megent.control import service as svcmod
    from megent.db import connect, migrate
    from megent.keychain import Keychain
    from megent.settings import Settings
    from tests.test_keychain import fake_helper
    c = connect(home.db); migrate(c); s = Settings(c)
    s.set("models.providers", [{"id": "anthropic", "kind": "anthropic", "context_size": 200000, "base_url": None}])
    s.set("models.slots", {"work": {"provider": "anthropic", "model": "m"}, "background": None, "screen": None})
    s.set("channels.feishu.enabled", True)
    s.mark_secret("model:anthropic"); s.mark_secret("feishu:app_secret"); c.close()
    helper = fake_helper("""
        def get(s, n):
            if n == "feishu:app_secret":
                raise RuntimeError("denied")
            return "sk-real-value-123456"
    """)
    runs = []
    real = svcmod.run_checks
    async def counting(ctx):
        runs.append(1); return await real(ctx)
    monkeypatch.setattr(svcmod, "run_checks", counting)
    svc = ControlService(home, ServiceDeps(keychain=Keychain(service="MEgent-test-x", timeout_s=2, helper_argv=helper)))
    stop = asyncio.Event(); task = asyncio.create_task(svc.run(stop))
    await asyncio.sleep(2.0)
    stop.set(); assert await asyncio.wait_for(task, 10) == 0
    assert 1 <= len(runs) <= 3, len(runs)

# ---- Task 30：总装 ----
async def test_service_wires_stage1_and_reapplies_forget_list_on_start(running_service_factory, home):
    from megent.memory.forget import ForgetList
    ForgetList(home.forget_list_file).append({"at": "2026-11-12T00:00:00.000Z", "kind": "folder_switch",
                                              "key": "工作/审计/"})
    async with running_service_factory() as svc:
        assert svc.conn.execute("SELECT kind, key FROM learn_switches").fetchall() == [("folder", "工作/审计/")]
        for name in ("memory", "recall", "copyme", "pipeline", "router", "sketch", "exam_runner"):
            assert getattr(svc, name) is not None
        names = [s.name for s in svc.registry.specs(["files_and_shell", "memory"])]
        assert "SearchMemory" in names

async def test_closing_draft_with_model_down_does_not_block_start(running_service_factory, home, monkeypatch):
    import asyncio
    hang = asyncio.Event()
    async def stuck(self):                                     # 像模型一直不通：补做卡住
        await hang.wait()
    monkeypatch.setattr("megent.distill.review.ReviewService.resume_closing", stuck)
    async with running_service_factory() as svc:              # 服务照样起来，客户端连得上
        assert await svc.client_api.call("home.get", {}) is not None
    hang.set()

async def test_first_start_does_not_extract_tasks_from_before(running_service_factory, home):
    """第一次起阶段 1 的服务：库里阶段 0 时结束的任务不排提取（提取调模型、花钱，Alex 没同意）。"""
    from megent.db import connect, migrate
    from megent.history.store import HistoryStore
    from megent.secrets.redact import Redactor
    from megent.tasks.store import TaskStore, TaskState
    c = connect(home.db); migrate(c)
    ts = TaskStore(c); t = ts.create(HistoryStore(c, Redactor()).new_session("x"), "旧任务", "client")
    ts.transition(t.id, TaskState.RUNNING, "start"); ts.transition(t.id, TaskState.DONE, "done"); c.close()
    async with running_service_factory() as svc:
        await asyncio.sleep(0.2)                                  # 提取循环起来就扫一遍
        assert svc.conn.execute("SELECT state, result FROM extraction_jobs WHERE ref=?", (t.id,)).fetchall() == [
            ("done", '{"skipped": "before_extraction_start"}')]
        assert svc.conn.execute("SELECT count(*) FROM model_calls").fetchone()[0] == 0
