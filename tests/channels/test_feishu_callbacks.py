# tests/channels/test_feishu_callbacks.py
import pytest
from megent.channels.feishu.channel import FeishuChannel, MENU_KEYS
from megent.cards import CardService, CardOption
from megent.outbox import Notifier, OutboxStore
from tests.fakes import FakeFeishuApi, FakeClock

@pytest.fixture
def env(conn, settings, tasks):
    settings.set("feishu.owner_open_id", "ou_owner")
    pushed, stops = [], []
    async def push(m, p): pushed.append((m, p))
    async def stop_all(via, request_id=None, feishu_ms=None): stops.append((via, request_id))
    notifier = Notifier(conn, lambda: ["feishu"], push, clock=FakeClock())
    cards = CardService(conn, notifier, push)
    ch = FeishuChannel(FakeFeishuApi(), settings, cards, OutboxStore(conn), notifier=notifier, stop_all=stop_all, tasks=tasks)
    return ch, cards, stops, conn

async def settle(ch):
    """等 on_menu 放到后台的清理做完。"""
    import asyncio
    while ch.background:
        await asyncio.gather(*list(ch.background), return_exceptions=True)

def stop_rows(conn):
    return conn.execute("SELECT id, feishu_sent_ms, finished_at FROM stop_requests ORDER BY id").fetchall()

OPTS = [CardOption("a", label="一"), CardOption("b", label="二")]

async def test_owner_click_resolves(env):
    ch, cards, stops, conn = env
    cid = await cards.create("t1", "test", {"text": "选"}, OPTS)
    resp = await ch.on_card_action("ou_owner", {"card_id": cid, "option": "a"})
    assert cards.get(cid).answer == "a" and cards.get(cid).answered_via == "feishu"
    assert resp["toast"]["type"] == "success"
    assert resp["card"]["data"]["body"]["elements"] == [{"tag": "markdown", "content": "已在飞书处理"}]

async def test_second_click_already_handled(env):
    ch, cards, stops, conn = env
    cid = await cards.create("t1", "test", {"text": "选"}, OPTS)
    await cards.answer(cid, "a", via="client")
    resp = await ch.on_card_action("ou_owner", {"card_id": cid, "option": "b"})
    assert resp["toast"]["content"] == "这张卡已经处理过了" and cards.get(cid).answer == "a"
    assert resp["card"]["data"]["body"]["elements"][0]["content"] == "已在客户端处理"

async def test_non_owner_click_ignored(env):
    ch, cards, stops, conn = env
    cid = await cards.create("t1", "test", {"text": "选"}, OPTS)
    assert await ch.on_card_action("ou_stranger", {"card_id": cid, "option": "a"}) == {}
    assert cards.is_open(cid)

async def test_menu_stop(env):
    ch, cards, stops, conn = env
    await ch.on_menu("ou_owner", "stop", 1_731_150_000_123)
    (rid, ms, _), = stop_rows(conn)
    assert ms == 1_731_150_000_123                                   # 停止请求带着 Alex 点菜单时飞书的时间
    await settle(ch)
    assert stops == [("feishu", rid)]                                # 清理按这条已落库的请求做

async def test_menu_stop_is_saved_together_with_its_dedupe_record(env, tasks, history):
    """第二十轮审阅：去重记录和停止请求一起提交；清理还没做就崩溃，重启后能补做，不会被当成重复忽略。"""
    from megent.tasks.store import TaskState
    ch, cards, stops, conn = env
    s = history.new_session("t_q"); queued = tasks.create(s, "排着队的活", "client", task_id="t_q")
    async def crash(via, request_id=None, feishu_ms=None): raise RuntimeError("crash before cleanup")
    ch.stop_all = crash
    await ch.on_menu("ou_owner", "stop", 1_000, event_id="ev_c")
    await settle(ch)
    assert tasks.get(queued.id).state is TaskState.CANCELLED and not tasks.queued()
    (rid, ms, finished), = stop_rows(conn)
    assert finished is None                                          # 清理没做完：重启时 resume_unfinished 补做
    await ch.on_menu("ou_owner", "stop", 1_000, event_id="ev_c")     # 飞书重推：去重挡掉，不会再记一次
    assert len(stop_rows(conn)) == 1

@pytest.mark.parametrize("key", [k for k in MENU_KEYS if k != "stop"])
async def test_menu_others_not_yet(env, key):
    ch, cards, stops, conn = env
    await ch.on_menu("ou_owner", key)
    body = conn.execute("SELECT body FROM outgoing ORDER BY id DESC LIMIT 1").fetchone()[0]
    assert "menu.not_yet" in body and stops == []

async def test_menu_event_redelivered_is_handled_once(env):
    ch, cards, stops, conn = env
    await ch.on_menu("ou_owner", "stop", 1_000, event_id="ev_1")
    await ch.on_menu("ou_owner", "stop", 1_000, event_id="ev_1")      # 飞书没等到回执，又推了一次
    await settle(ch)
    assert len(stops) == 1 and len(stop_rows(conn)) == 1

async def test_menu_callback_replies_after_saving_and_cleans_up_in_background(env):
    import asyncio, time
    from types import SimpleNamespace as NS
    ch, cards, stops, conn = env
    ch.loop = asyncio.get_running_loop(); done = asyncio.Event()
    async def slow_stop(via, request_id=None, feishu_ms=None):
        await asyncio.sleep(3); done.set()                            # "停"要等进程和容器
    ch.stop_all = slow_stop
    data = NS(header=NS(create_time="1000", event_id="ev_9"),
              event=NS(operator=NS(operator_id=NS(open_id="ou_owner")), event_key="stop"))
    t0 = time.monotonic(); await asyncio.to_thread(ch._on_menu_sync, data)
    assert time.monotonic() - t0 < 1.0                                # 很快回给飞书，不会被重推
    assert len(stop_rows(conn)) == 1                                  # 回之前停止请求已经落库
    await asyncio.wait_for(done.wait(), 5)                            # 清理在后台照常做完

async def test_menu_reply_is_failure_until_the_stop_is_saved(env, monkeypatch):
    """第二十二轮审阅：用 lark-oapi 1.7.5 的长连接处理流程（配我们的 LiteDispatcher）看实际回给飞书的码：落库了才回 200，没确认落库回 500。"""
    import asyncio, json
    import lark_oapi.ws.client as wsc
    from megent.channels.feishu.lark_lite import LiteDispatcher
    from lark_oapi.ws.pb.pbbp2_pb2 import Frame
    from lark_oapi.ws.const import HEADER_MESSAGE_ID, HEADER_TRACE_ID, HEADER_SUM, HEADER_SEQ, HEADER_TYPE
    from lark_oapi.ws.enum import MessageType
    ch, cards, stops, conn = env
    ch.loop = asyncio.get_running_loop()
    def frame(event_id):
        ev = {"schema": "2.0", "header": {"event_id": event_id, "event_type": "application.bot.menu_v6",
              "create_time": "1000", "token": "", "app_id": "cli_x", "tenant_key": "t"},
              "event": {"operator": {"operator_id": {"open_id": "ou_owner"}}, "event_key": "stop", "timestamp": 1}}
        f = Frame(SeqID=1, LogID=1, service=1, method=1); f.payload = json.dumps(ev).encode()
        for k, v in ((HEADER_MESSAGE_ID, event_id), (HEADER_TRACE_ID, "t"), (HEADER_SUM, "1"), (HEADER_SEQ, "0"),
                     (HEADER_TYPE, MessageType.EVENT.value)):
            h = f.headers.add(); h.key = k; h.value = v
        return f
    async def reply_code(event_id):
        handler = LiteDispatcher.builder("", "").register_p2_application_bot_menu_v6(ch._on_menu_sync).build()
        client = wsc.Client("cli_x", "s", event_handler=handler)
        written = []
        async def capture(b): written.append(b)
        client._write_message = capture
        await asyncio.to_thread(asyncio.run, client._handle_data_frame(frame(event_id)))   # 和长连接线程一样，在另一个线程里跑
        out = Frame(); out.ParseFromString(written[0])
        return json.loads(out.payload)["code"]
    assert await reply_code("ev_fast") == 200 and len(stop_rows(conn)) == 1     # 落库了才回成功
    real = ch.on_menu
    async def busy_loop(*a, **kw):
        await asyncio.sleep(3); await real(*a, **kw)                            # 主事件循环忙，2.5 秒内轮不到落库
    monkeypatch.setattr(ch, "on_menu", busy_loop)
    assert await reply_code("ev_slow") == 500 and len(stop_rows(conn)) == 1     # 没确认落库：回失败，飞书会重推
    await asyncio.sleep(1)
    assert len(stop_rows(conn)) == 2                                            # 后台那次照常落库
    monkeypatch.setattr(ch, "on_menu", real)
    assert await reply_code("ev_slow") == 200 and len(stop_rows(conn)) == 2     # 重推来了：去重挡掉，回成功
    await settle(ch)

async def test_slow_card_callback_answers_feishu_in_time(env, monkeypatch):
    import asyncio, time
    from types import SimpleNamespace as NS
    ch, cards, stops, conn = env
    ch.loop = asyncio.get_running_loop()
    async def slow(op, value):
        await asyncio.sleep(5); return {}
    monkeypatch.setattr(ch, "on_card_action", slow)
    data = NS(event=NS(operator=NS(open_id="ou_owner"), action=NS(value={"card_id": "c", "option": "a"})))
    t0 = time.monotonic(); resp = await asyncio.to_thread(ch._on_card_sync, data)
    assert time.monotonic() - t0 < 3.5 and resp is not None           # 3 秒内回了飞书，不抛

async def test_card_answered_in_feishu_is_patched_even_if_callback_reply_is_lost(env):
    """第二十轮审阅：回调超时只回了空回复，飞书上的卡也要由发件箱改成已处理。"""
    from megent.outbox import OutboxStore
    ch, cards, stops, conn = env
    cid = await cards.create("t1", "test", {"text": "选"}, OPTS)
    cards.record_rendering(cid, "feishu", "om_card")
    await ch.on_card_action("ou_owner", {"card_id": cid, "option": "a"})     # 假设这次的回复没回上飞书
    store = OutboxStore(conn)
    upd = [i for g in store.pending_groups("feishu") for i in g if i.kind == "card_update"]
    assert len(upd) == 1
    assert (await ch.deliver(store.mark_attempt_started(upd[0].id))).ok
    assert ch.api.patched[-1][0] == "om_card"                                # 真的调了更新接口

async def test_menu_non_owner_ignored(env):
    ch, cards, stops, conn = env
    await ch.on_menu("ou_stranger", "stop")
    assert stops == []


# ---- Task 27：飞书菜单 ----
@pytest.fixture
def channel(env):
    return env[0]


async def test_menu_copy_me_runs_action_and_pause_still_not_yet(channel, conn, settings):
    import asyncio, json
    ran = []
    async def start(): ran.append("copy_me")
    channel.menu_actions = {"copy_me": start}
    settings.set("feishu.owner_open_id", "ou_owner")
    await channel.on_menu("ou_owner", "copy_me", 1, "ev1"); await asyncio.sleep(0.05)
    await channel.on_menu("ou_owner", "pause_all", 2, "ev2"); await asyncio.sleep(0.05)
    assert ran == ["copy_me"]
    keys = [json.loads(b)["text_key"] for (b,) in conn.execute("SELECT body FROM outgoing")]
    assert keys == ["menu.not_yet"]
