# tests/control/test_client_api.py
import pytest
from megent.control.client_api import ClientApi
from megent.control.health import HealthView
from megent.control.intake import Intake
from megent.keychain import KnownSecrets
from megent.cards import CardService, CardOption
from megent.outbox import Notifier, OutboxStore
from megent.rpc.protocol import RpcError, UNAUTHORIZED, INVALID_PARAMS
from megent.rpc.server import Principal
from tests.fakes import FakeKeychain, FakeClock

P = Principal(kind="client", pid=1)

@pytest.fixture
def env(conn, home, tasks, history, settings):
    pushed, stops, toggles, rechecks = [], [], [], []
    async def push(m, p): pushed.append((m, p))
    async def stop_all(via, request_id=None): stops.append(via)
    async def toggle(ch, what): toggles.append((ch, what))
    notifier = Notifier(conn, lambda: ["feishu"], push, clock=FakeClock())
    cards = CardService(conn, notifier, push)
    intake = Intake(conn, home, tasks, history, stop_all, lambda: None, push=push)
    health = HealthView(lambda: [], type("M", (), {"health_problem": lambda self: None})(), OutboxStore(conn), lambda: [])
    kc = FakeKeychain(); known = KnownSecrets()
    api = ClientApi(conn, settings, kc, cards, notifier, intake, stop_all, health, lambda: None, toggle, known, push=push,
                    recheck=lambda: rechecks.append(1))
    h = api.handlers()
    async def call(method, params=None):
        return await h[method](P, params or {})
    call.pushed = pushed                                  # 推给客户端的，测试里看
    call.api = api
    call.rechecks = rechecks                              # 叫自检马上重跑的次数
    return call, cards, kc, settings, stops, toggles, known, tasks, conn

async def test_home_needs_you_and_health_one_line(env):
    call, cards, *_ = env
    await call("debug.card_test")
    home = await call("home.get")
    assert len(home["needs_you"]) == 1
    card = home["needs_you"][0]
    assert card["prompt"] == "测试卡：随便选一个" and [o["label"] for o in card["options"]] == ["选项一", "选项二"]
    assert home["health"] == {"ok": True, "problems": []}
    from megent.control.client_api import API_VERSION
    assert home["api_version"] == API_VERSION == 14

async def test_health_shows_unfinished_stop(conn):
    from megent.outbox import OutboxStore
    m = type("M", (), {"health_problem": lambda self: None})()
    hv = HealthView(lambda: [], m, OutboxStore(conn), lambda: [],
                    stop_problem=lambda: {"text_key": "health.stop_incomplete", "params": {"left": 1}})
    assert [p["text"] for p in hv.problems()] == ["有 1 个任务的沙箱或进程还没清理干净"]

async def test_health_shows_enabled_channel_that_is_not_running(conn):
    from megent.outbox import OutboxStore
    m = type("M", (), {"health_problem": lambda self: None})()
    hv = HealthView(lambda: [], m, OutboxStore(conn), lambda: [], not_running=lambda: ["feishu"])
    assert [p["text"] for p in hv.problems()] == ["飞书连不上：not_started"]

async def test_saving_settings_or_keys_rechecks_right_away(env):
    """第十七轮审阅：填好配置、存好 key 之后，首页的自检结果马上重算，不等 10 分钟。"""
    call, *_ = env
    await call("settings.set", {"key": "ui.language", "value": "zh-Hans"})
    assert len(call.rechecks) == 1
    await call("secret.set", {"name": "model:anthropic", "value": "sk-ant-secret-value-123"})
    assert len(call.rechecks) == 2

async def test_health_feishu_down_only_after_60s_disconnected(conn):
    import time as _t
    from megent.outbox import OutboxStore
    m = type("M", (), {"health_problem": lambda self: None})()
    ch = type("C", (), {"name": "feishu", "connected": True, "disconnected_since": None})()
    hv = HealthView(lambda: [], m, OutboxStore(conn), lambda: [ch])
    assert hv.problems() == []                                             # 连着
    ch.connected, ch.disconnected_since = False, _t.monotonic() - 30
    assert hv.problems() == []                                             # 断了不到 60 秒
    ch.disconnected_since = _t.monotonic() - 61
    assert [p["text"] for p in hv.problems()] == ["飞书连不上：disconnected"]

async def test_chat_list_page_not_eaten_by_card_updates(env):
    from megent.outbox import OutgoingKind
    call, cards, *_ = env
    cards.notifier.enqueue(None, OutgoingKind.TEXT, {"text": "早一点的话"}, channels=[])
    for _ in range(60):
        cards.notifier.enqueue(None, OutgoingKind.CARD_UPDATE, {"card_id": "c", "text_key": "card.resolved_in.client"}, channels=[])
    items = await call("chat.list", {"limit": 50})
    assert [i["text"] for i in items if i["who"] == "it"] == ["早一点的话"]   # 60 条卡片更新不占这一页

async def test_health_change_pushes_home_changed(conn):
    from megent.outbox import OutboxStore
    m = type("M", (), {"health_problem": lambda self: None})()
    state, pushed = {"down": []}, []
    async def push(method, params): pushed.append(method)
    hv = HealthView(lambda: [], m, OutboxStore(conn), lambda: [], not_running=lambda: state["down"])
    assert await hv.check_changed(push) is False and pushed == []           # 第一次只记下现状
    state["down"] = ["feishu"]                                               # 飞书掉了：没有别的推送会告诉客户端
    assert await hv.check_changed(push) is True and pushed == ["home.changed"]
    assert await hv.check_changed(push) is False                             # 没变不重复推
    state["down"] = []
    assert await hv.check_changed(push) is True and pushed == ["home.changed", "home.changed"]

async def test_count_matches_open_cards(env):
    call, cards, *_ = env
    for _ in range(3):
        await call("debug.card_test")
    home = await call("home.get")
    await cards.answer(home["needs_you"][0]["card_id"], "a", via="client")
    assert len((await call("home.get"))["needs_you"]) == 2

async def test_recent_shows_plain_status(env):
    call, *_ = env
    await call("chat.send", {"client_msg_id": "u1", "text": "帮我做件事"})
    recent = (await call("home.get"))["recent"]
    assert recent[0]["status"] == "排着队" and "queued" not in str(recent)

async def test_secret_set_goes_to_keychain_and_never_returned(env):
    call, cards, kc, settings, stops, toggles, known, *_ = env
    await call("secret.set", {"name": "model:anthropic", "value": "sk-ant-secret-value-123"})
    assert kc.data["model:anthropic"] == "sk-ant-secret-value-123"
    assert "sk-ant-secret-value-123" in known.values()         # 之后它也会被脱敏
    got = await call("settings.get")
    assert "sk-ant-secret-value-123" not in str(got) and got["secrets_present"] == {"model:anthropic": True}

async def test_secret_change_that_completes_late_is_finished_later(env):
    """第十四轮审阅：钥匙串弹窗没人点，写入超时；之后 Alex 点了允许、写进去了，保存标记、飞书连接要跟上。删除也一样。"""
    call, cards, kc, settings, stops, toggles, known, *_ = env
    kc.pending = True
    with pytest.raises(RpcError) as ei:
        await call("secret.set", {"name": "feishu:app_secret", "value": "fs-late-secret-123"})
    assert ei.value.message == "keychain pending"
    assert "fs-late-secret-123" in known.values()                          # 结果未知时也已经会被脱敏
    assert (await call("settings.get"))["secrets_present"] == {} and toggles == []
    kc.data["feishu:app_secret"] = "fs-late-secret-123"                    # 小助手那边：Alex 点了允许，写进去了
    await call.api.on_keychain_late("set", "feishu:app_secret", True)
    assert (await call("settings.get"))["secrets_present"] == {"feishu:app_secret": True}
    assert toggles == [("feishu", "app_secret")] and ("settings.changed", {}) in call.pushed
    with pytest.raises(RpcError):
        await call("secret.delete", {"name": "feishu:app_secret"})
    assert (await call("settings.get"))["secrets_present"] == {"feishu:app_secret": True}   # 没确认删掉之前不改
    kc.data.pop("feishu:app_secret")
    await call.api.on_keychain_late("delete", "feishu:app_secret", True)
    assert (await call("settings.get"))["secrets_present"] == {}
    assert toggles == [("feishu", "app_secret"), ("feishu", "app_secret")]
    await call.api.on_keychain_late("set", "model:anthropic", False)       # 晚到的失败：什么都不改
    assert (await call("settings.get"))["secrets_present"] == {} and len(toggles) == 2

async def test_secret_saved_during_background_refresh_stays_redacted(env):
    """第十五轮审阅：每 10 分钟的自检正在刷新脱敏清单时保存新 key，保存成功后它必须还在清单里。"""
    import asyncio
    call, cards, kc, settings, stops, toggles, known, *_ = env
    kc.data.update({"model:anthropic": "sk-old-value-AAAA1111", "model:openai": "sk-old-value-BBBB2222"})
    gate = asyncio.Event()
    async def slow_values(names):
        snap = [kc.data[n] for n in names if n in kc.data]   # 读的是刷新开始时钥匙串里的样子
        await gate.wait(); return snap
    kc.values = slow_values
    r = asyncio.create_task(known.refresh(kc, ["model:anthropic", "model:openai"]))
    await asyncio.sleep(0.05)
    await call("secret.set", {"name": "mail:qq", "value": "mailcode-CCCC3333"})
    gate.set(); assert await r is True
    assert "mailcode-CCCC3333" in known.values()

async def test_secret_name_validated(env):
    call, *_ = env
    with pytest.raises(RpcError) as ei:
        await call("secret.set", {"name": "../../etc", "value": "x"})
    assert ei.value.code == INVALID_PARAMS

@pytest.mark.parametrize("key", ["feishu.owner_open_id", "client.requirement", "secrets.names"])
async def test_protected_settings_rejected(env, key):
    call, *_ = env
    with pytest.raises(RpcError) as ei:
        await call("settings.set", {"key": key, "value": "x"})
    assert ei.value.code == UNAUTHORIZED

async def test_invalid_setting_value(env):
    call, *_ = env
    with pytest.raises(RpcError) as ei:
        await call("settings.set", {"key": "ui.language", "value": "fr"})
    assert ei.value.code == INVALID_PARAMS

async def test_language_switch_applies(env):
    call, *_ = env
    await call("settings.set", {"key": "ui.language", "value": "en"})
    try:
        await call("debug.card_test")
        assert (await call("home.get"))["needs_you"][0]["prompt"] == "Test card: pick one"
    finally:
        await call("settings.set", {"key": "ui.language", "value": "zh-Hans"})

async def test_feishu_toggle_calls_back(env):
    call, cards, kc, settings, stops, toggles, *_ = env
    await call("settings.set", {"key": "channels.feishu.enabled", "value": False})
    assert toggles == [("feishu", "enabled")]

async def test_feishu_credential_changes_call_back(env):
    call, cards, kc, settings, stops, toggles, *_ = env
    await call("settings.set", {"key": "channels.feishu.app_id", "value": "cli_new"})
    await call("secret.set", {"name": "feishu:app_secret", "value": "fs-new-secret-123"})
    await call("secret.delete", {"name": "feishu:app_secret"})
    await call("secret.set", {"name": "model:anthropic", "value": "sk-ant-secret-value-123"})   # 别的 key 不碰飞书
    assert toggles == [("feishu", "app_id"), ("feishu", "app_secret"), ("feishu", "app_secret")]

async def test_chat_send_dedupes_by_client_msg_id(env):
    call, *_, tasks, conn = env
    a = await call("chat.send", {"client_msg_id": "u1", "text": "hi"})
    b = await call("chat.send", {"client_msg_id": "u1", "text": "hi"})
    assert not a["duplicate"] and b["duplicate"] and len(tasks.active()) == 1

async def test_chat_list_merges_you_and_it(env):
    call, cards, kc, settings, stops, toggles, known, tasks, conn = env
    await call("chat.send", {"client_msg_id": "u1", "text": "你好"})
    await call("debug.card_test")
    items = await call("chat.list", {"limit": 10})
    assert [i["who"] for i in items] == ["it", "you"] and items[1]["text"] == "你好" and items[0]["card"]

async def test_begin_binding_when_feishu_is_on_but_not_running(env):
    call, cards, kc, settings, *_ = env
    settings.set("channels.feishu.enabled", True)                      # binding_getter 返回 None：还没起来
    with pytest.raises(RpcError) as ei:
        await call("feishu.begin_binding")
    assert ei.value.code == INVALID_PARAMS and "feishu not started" in str(ei.value)

async def test_chat_list_pages_through_everything_once(env):
    from megent.outbox import OutgoingKind
    call, cards, *_ = env
    for i in range(3):                                                  # 连着写，很多条会落在同一毫秒
        await call("chat.send", {"client_msg_id": f"p{i}", "text": f"第{i}句"})
        await cards.notifier.say(None, OutgoingKind.TEXT, {"text": f"回{i}"}, channels=[])
    seen, before = [], None
    while page := await call("chat.list", {"limit": 1, "before_id": before}):
        seen += [f'{i["who"]}:{i["id"]}' for i in page]; before = seen[-1]
    assert len(seen) == len(set(seen)) == 6                             # 一页一条翻到底，不漏不重

async def test_stop_all(env):
    call, cards, kc, settings, stops, *_ = env
    await call("stop.all")
    assert stops == ["client"]

async def test_pushed_and_listed_items_match_shared_samples(env, tmp_path):
    import json
    from pathlib import Path
    from megent.outbox import OutgoingKind
    call, cards, *_ = env
    samples = json.loads((Path(__file__).resolve().parents[2] / "client/Tests/MEgentCoreTests/Fixtures/chat_items.json").read_text())
    keys = set(samples[0])
    assert all(set(s) == keys for s in samples) and {s["kind"] for s in samples} == {"text", "card", "file", "user"}
    f = tmp_path / "报告.docx"; f.write_bytes(b"x")
    await call("chat.send", {"client_msg_id": "u1", "text": "帮我做件事"})          # 你说的
    await call("debug.card_test")                                                    # 一张卡
    await cards.notifier.say("t1", OutgoingKind.TEXT, {"text": "做好了"})            # 一句回复
    await cards.notifier.say("t1", OutgoingKind.FILE, {"path": str(f), "name": "报告.docx"})
    listed = await call("chat.list", {"limit": 10})
    pushed = [p["item"] for m, p in call.pushed if m == "chat.appended"]
    for item in listed + pushed:
        assert set(item) == keys, item                                               # 和客户端测试用的样例同样的字段
        assert isinstance(item["id"], int) and isinstance(item["text"], str) and isinstance(item["files"], list)
        assert (item["card"] is not None) == (item["kind"] == "card")
    import re
    for item in samples + listed + pushed:                   # 样例和真数据的时间格式一样（now_iso，带毫秒、Z 结尾；第十八轮审阅）
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", item["created_at"]), item["created_at"]
    assert {(i["who"], i["id"]): i for i in pushed} == {(i["who"], i["id"]): i for i in listed}   # 推的和读的一模一样

# ---- Task 30：客户端接口第 2 版 ----

@pytest.fixture
def api_stage1(env):
    """在阶段 0 的 env（api 夹具）基础上多传 copyme、profile、pipeline 三个桩。"""
    from types import SimpleNamespace
    from megent.distill.inventory import Inventory, SourceEntry
    call = env[0]
    base = call.api
    class CopyMeStub:
        def __init__(self): self.calls = []
        def active(self): return False
        async def start(self, via, persona_id="pe_me"): self.calls.append(("start", via))
        async def end(self, reason): self.calls.append(("end", reason))
    class ProfileStub:
        async def export(self): return 1
    class PipelineStub:
        def __init__(self): self.confirmed = []
        def new_run(self):
            inv = Inventory(sources=[SourceEntry(no=1, name="Acme工作", kind="folder", part_key="import.part.docs",
                                                 blocks=[], files=[("Acme工作/a.docx", "docx", 10)],
                                                 default_selected=True, unselected_reason=None,
                                                 default_drawer="work", est_input=100, est_output=10)])
            return "im_1", inv
        async def confirm(self, run_id, sel): self.confirmed.append((run_id, sel))
        def status(self): return None
        def findings(self, run_id): return []
    stubs = SimpleNamespace(copyme=CopyMeStub(), profile=ProfileStub(), pipeline=PipelineStub())
    api = ClientApi(base.conn, base.settings, base.keychain, base.cards, base.notifier, base.intake, base.stop_all,
                    base.health, base.binding_getter, base.on_channel_change, base.known, push=base.push,
                    recheck=base.recheck, copyme=stubs.copyme, profile=stubs.profile, pipeline=stubs.pipeline)
    return api, stubs

import json, pytest
from megent.control.client_api import API_VERSION, CLIENT_METHODS
from megent.rpc.protocol import RpcError

def test_api_version_2_and_methods():
    assert API_VERSION == 14
    assert {"copyme.start", "copyme.end", "profile.export", "import.inventory", "import.confirm",
            "import.findings", "file.path"} <= CLIENT_METHODS

async def test_home_has_copyme_and_import(api_stage1):
    api, stubs = api_stage1
    stubs.pipeline.status = lambda: {"run_id": "im_1", "state": "trial", "text": "正在试读"}
    h = await api.home_get(None, {})
    assert h["copyme"] == {"active": False, "persona_id": None} and h["import"]["state"] == "trial"

async def test_chat_send_with_files_copies_not_moves(api_stage1, tmp_path, home, conn):
    api, _ = api_stage1
    f = tmp_path / "报价.pdf"; f.write_bytes(b"%PDF-1.4")
    r = await api.chat_send(None, {"client_msg_id": "c1", "text": "看看这个", "files": [str(f)]})
    assert f.exists() and r["task_id"]
    assert (home.tasks_root / r["task_id"] / "work" / "报价.pdf").read_bytes() == b"%PDF-1.4"

async def test_chat_send_rejects_bad_files(api_stage1, tmp_path):
    api, _ = api_stage1
    for files in (["relative.pdf"], [str(tmp_path)], [str(tmp_path / f"{i}.md") for i in range(11)]):
        with pytest.raises(RpcError):
            await api.chat_send(None, {"client_msg_id": "c2", "text": "", "files": files})

async def test_file_path_only_for_file_outgoing(api_stage1, conn, home):
    api, _ = api_stage1
    p = home.exports_dir / "a.docx"; p.write_bytes(b"x")
    oid = api.notifier.enqueue(None, "file", {"name": "a.docx", "path": str(p)})
    assert (await api.file_path(None, {"outgoing_id": oid}))["path"] == str(p)
    tid = api.notifier.enqueue(None, "text", {"text": "hi"})
    with pytest.raises(RpcError):
        await api.file_path(None, {"outgoing_id": tid})

async def test_import_inventory_strips_full_and_confirm_validates(api_stage1):
    api, stubs = api_stage1
    inv = await api.import_inventory(None, {})
    assert "_full" not in inv and inv["run_id"] == "im_1"
    with pytest.raises(RpcError):
        await api.import_confirm(None, {"run_id": "im_1", "selected": [99], "mine": [], "drawers": {},
                                        "names": ["Alex"], "extra_excludes": []})
    await api.import_confirm(None, {"run_id": "im_1", "selected": [1], "mine": [1], "drawers": {"1": "work"},
                                    "names": ["Alex"], "extra_excludes": []})
    assert stubs.pipeline.confirmed[0][1].drawers == {1: "work"}

async def test_quarantine_blocks_import_and_copyme(api_stage1, settings):
    """恢复快照的隔离期间（system.quarantine）不开导入、不开"复制我"。"""
    api, stubs = api_stage1
    settings.set("system.quarantine", True)
    for coro in (api.import_inventory(None, {}), api.copyme_start(None, {})):
        with pytest.raises(RpcError) as ei:
            await coro
        assert ei.value.message == "quarantine"
    assert stubs.copyme.calls == []

async def test_import_busy_and_missing_parts(api_stage1, conn):
    from megent.distill.pipeline import ImportBusy
    api, stubs = api_stage1
    def busy(): raise ImportBusy("im_9", "trial")
    stubs.pipeline.new_run = busy
    with pytest.raises(RpcError) as ei:
        await api.import_inventory(None, {})
    assert ei.value.message == "import busy" and ei.value.data == {"run_id": "im_9", "state": "trial"}
    oid = api.notifier.enqueue(None, "file", {"name": "gone.docx", "path": "/nonexistent/gone.docx"})
    with pytest.raises(RpcError) as ei:
        await api.file_path(None, {"outgoing_id": oid})
    assert ei.value.message == "no such file"
    bare = ClientApi(api.conn, api.settings, api.keychain, api.cards, api.notifier, api.intake, api.stop_all,
                     api.health, api.binding_getter, api.on_channel_change, api.known)
    with pytest.raises(RpcError) as ei:
        await bare.copyme_start(None, {})
    assert ei.value.message == "not available"
    assert (await bare.home_get(None, {}))["copyme"] == {"active": False, "persona_id": None}

async def test_copyme_and_profile_methods(api_stage1):
    api, stubs = api_stage1
    assert await api.copyme_start(None, {}) == {} and await api.copyme_end(None, {}) == {}
    assert stubs.copyme.calls == [("start", "client"), ("end", "user")]
    assert await api.profile_export(None, {}) == {"outgoing_id": 1}

async def test_settings_lists_languages_for_the_picker(env):
    call, *_ = env
    langs = (await call("settings.get"))["languages_available"]
    assert {"id": "zh-Hans", "name": "中文（简体）"} in langs and {"id": "en", "name": "English"} in langs


async def test_home_import_prompt_until_done_or_dismissed(api_stage1, conn, settings):
    api, _ = api_stage1
    assert (await api.home_get(None, {}))["import_prompt"] is True            # 新装：要提示
    conn.execute("INSERT INTO import_runs (id, state, inventory, created_at, updated_at) "
                 "VALUES ('im_open', 'inventoried', '{}', 't', 't')")
    assert (await api.home_get(None, {}))["import_prompt"] is True            # 做了一半：还要提示
    conn.execute("INSERT INTO import_runs (id, state, inventory, created_at, updated_at) "
                 "VALUES ('im_done', 'done', '{}', 't', 't')")
    assert (await api.home_get(None, {}))["import_prompt"] is False           # 做完过一次：不提示
    conn.execute("DELETE FROM import_runs WHERE id='im_done'")
    settings.set("import.prompt_dismissed", True)
    assert (await api.home_get(None, {}))["import_prompt"] is False           # 点过忽略：永远不提示


async def test_home_import_prompt_hidden_in_quarantine(api_stage1, settings):
    api, _ = api_stage1
    settings.set("system.quarantine", True)
    assert (await api.home_get(None, {}))["import_prompt"] is False


def test_import_prompt_dismissed_is_client_writable():
    from megent.settings import CLIENT_WRITABLE_KEYS, DEFAULTS
    assert DEFAULTS["import.prompt_dismissed"] is False
    assert "import.prompt_dismissed" in CLIENT_WRITABLE_KEYS


async def test_import_set_folders_validates_and_saves(api_stage1, settings, home, tmp_path_factory):
    api, _ = api_stage1
    a = tmp_path_factory.mktemp("docs") / "资料"; (a / "子").mkdir(parents=True)
    b = tmp_path_factory.mktemp("more")
    assert await api.import_set_folders(None, {"paths": [str(a), str(b)]}) == {"ok": True}
    assert settings.get("import.folders") == [str(a.resolve()), str(b.resolve())]
    bad = [
        [str(a), str(a / "子")],                 # 一个套一个
        [str(home.home)],                        # MEgent 自己的数据
        ["/"],
        [str(a / "没有这个")],
    ]
    for paths in bad:
        r = await api.import_set_folders(None, {"paths": paths})
        assert r["ok"] is False and r["problems"] and all(p["text"] for p in r["problems"])
    assert settings.get("import.folders") == [str(a.resolve()), str(b.resolve())]   # 有问题就一个不改
    with pytest.raises(RpcError):
        await api.import_set_folders(None, {"paths": ["relative/x"]})
    assert await api.import_set_folders(None, {"paths": []}) == {"ok": True}
    assert settings.get("import.folders") == []
    assert "import.set_folders" in CLIENT_METHODS


async def test_import_confirm_maps_home_excludes_to_picked(api_stage1):
    from megent.distill.inventory import Inventory, SourceEntry
    api, stubs = api_stage1
    root = "/Volumes/Work/资料"
    def new_run():
        inv = Inventory(sources=[SourceEntry(no=1, name=root, kind="picked", part_key="import.part.docs", blocks=[],
                                             files=[("@picked/abc/a.docx", "docx", 10)], default_selected=True,
                                             unselected_reason=None, default_drawer="work", est_input=1,
                                             est_output=1)], roots={"abc": root})
        return "im_1", inv
    stubs.pipeline.new_run = new_run
    await api.import_inventory(None, {})
    await api.import_confirm(None, {"run_id": "im_1", "selected": [1], "mine": [], "drawers": {},
                                    "names": ["Alex"], "extra_excludes": [root + "/私人", "旧/草稿"]})
    assert stubs.pipeline.confirmed[0][1].extra_excludes == ["@picked/abc/私人", "旧/草稿"]
