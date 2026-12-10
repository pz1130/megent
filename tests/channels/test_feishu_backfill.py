# tests/channels/test_feishu_backfill.py
import asyncio
import pytest
from megent.channels.feishu.backfill import Backfill, ReadPosition
from megent.channels.feishu.inbound import FeishuInbound
from megent.control.intake import Intake
from tests.fakes import FakeFeishuApi, raw

@pytest.fixture
def env(conn, home, tasks, history, settings):
    settings.set("feishu.owner_open_id", "ou_owner"); settings.set("feishu.owner_chat_id", "oc_1")
    handled = []
    async def stop_all(v, request_id=None): pass
    intake = Intake(conn, home, tasks, history, stop_all, lambda: None)
    real_handle = intake.handle
    async def recording(msg):
        r = await real_handle(msg); handled.append((msg.external_id, r.duplicate)); return r
    intake.handle = recording
    api = FakeFeishuApi(); positions = ReadPosition(conn)
    inbound = FeishuInbound(settings, intake, api, home, positions=positions)
    return Backfill(api, positions, inbound, settings), inbound, api, positions, handled

def first_seen(handled):
    return [mid for mid, dup in handled if not dup]

def live(mid, text, sender="ou_owner", offset_ms=0):
    import time
    from megent.channels.feishu.inbound import ParsedMessage
    return ParsedMessage(mid, "oc_1", "p2p", sender, "user", "text", text, None, None, int(time.time() * 1000) + offset_ms, None)

def inbound_with_stops(conn, home, tasks, history, settings, binding=None):
    settings.set("feishu.owner_open_id", "ou_owner")
    stops = []
    async def stop_all(v, request_id=None): stops.append(v)
    intake = Intake(conn, home, tasks, history, stop_all, lambda: None)
    return FeishuInbound(settings, intake, FakeFeishuApi(), home, binding=binding, positions=ReadPosition(conn)), stops

async def test_owner_stop_is_not_held_during_backfill(conn, home, tasks, history, settings):
    inbound, stops = inbound_with_stops(conn, home, tasks, history, settings)
    inbound.hold()                                              # 断线后、补收中：实时消息先攒着
    await inbound.on_message(live("om_s", "停"))
    assert stops == ["feishu"]                                  # "停"不等补收，马上生效
    await inbound.on_message(live("om_x", "帮我做件事", offset_ms=1000))   # "停"之后发的，照常攒着
    assert tasks.active() == []
    await inbound.release()
    assert len(tasks.active()) == 1                             # 放出来以后照常处理（它是"停"之后发的）

async def test_owner_stop_during_rebinding_still_stops(conn, home, tasks, history, settings):
    class FakeBinding:
        def __init__(self): self.offered = []
        def active(self): return True
        async def offer(self, m): self.offered.append(m.message_id)
    b = FakeBinding()
    inbound, stops = inbound_with_stops(conn, home, tasks, history, settings, binding=b)
    await inbound.on_message(live("om_s", "停"))                            # 已绑定的本人发"停"
    await inbound.on_message(live("om_n", "我是新账号", sender="ou_new"))     # 绑定窗口里的新候选
    assert stops == ["feishu"] and b.offered == ["om_n"]

async def test_backfill_after_disconnect_in_order_once(env):
    backfill, inbound, api, positions, handled = env
    positions.advance("oc_1", 1_000_000, "om_1")
    api.history = [raw("om_1", 1_000_000), raw("om_2", 2_000_000), raw("om_3", 3_000_000), raw("om_4", 4_000_000)]
    assert await backfill.run() == 3                        # om_1 就是记录的那一条，跳过
    assert first_seen(handled) == ["om_2", "om_3", "om_4"]
    assert positions.get("oc_1") == (4_000_000, "om_4")
    assert await backfill.run() == 0                        # 再跑一次，没有新的
    assert first_seen(handled) == ["om_2", "om_3", "om_4"]

async def test_start_time_is_seconds_floor(env):
    backfill, inbound, api, positions, handled = env
    positions.advance("oc_1", 1_731_150_000_999, "om_x")
    await backfill.run()
    assert api.last_start_time_s == 1_731_150_000

async def test_skips_bot_messages(env):
    backfill, inbound, api, positions, handled = env
    positions.advance("oc_1", 1_000, "om_0")
    api.history = [raw("om_bot", 2_000_000, sender="cli_bot", sender_type="app"), raw("om_2", 3_000_000)]
    await backfill.run()
    assert first_seen(handled) == ["om_2"]

async def test_no_position_fetches_nothing(env):
    backfill, inbound, api, positions, handled = env
    api.history = [raw("om_2", 3_000_000)]
    assert await backfill.run() == 0 and handled == []

async def test_position_only_moves_forward(conn):
    p = ReadPosition(conn)
    p.advance("oc_1", 5_000, "om_5"); p.advance("oc_1", 3_000, "om_3")
    assert p.get("oc_1") == (5_000, "om_5")

async def test_event_during_backfill_processed_once(env):
    backfill, inbound, api, positions, handled = env
    positions.advance("oc_1", 1_000, "om_1")
    api.history = [raw("om_2", 2_000_000), raw("om_3", 3_000_000)]
    from megent.channels.feishu.inbound import parse_raw
    async def live_events_arrive():
        await inbound.on_message(parse_raw(raw("om_2", 2_000_000)))     # 和补收里的 om_2 撞上
        await inbound.on_message(parse_raw(raw("om_4", 4_000_000)))     # 补收时还没有的新消息
    api.on_page = live_events_arrive
    await backfill.run()
    assert first_seen(handled) == ["om_2", "om_3", "om_4"]

async def test_backfill_loop_waits_for_connect_before_first_run():
    """第十八轮审阅：先跑再等的话，长连接还没连上就把"先攒着"放开了。"""
    import asyncio
    from megent.channels.feishu.backfill import backfill_loop
    runs, wake = [], asyncio.Event()
    class B:
        async def run(self): runs.append(1); return 0
    task = asyncio.create_task(backfill_loop(B(), wake, interval_s=0.3))
    await asyncio.sleep(0.1); assert runs == []               # 还没连上：不先跑
    wake.set(); await asyncio.sleep(0.05); assert runs == [1]  # 连上了：马上补收
    await asyncio.sleep(0.4); assert runs == [1, 1]            # 之后到点兜底照样跑
    task.cancel()

async def test_backfill_while_disconnected_keeps_holding(env):
    backfill, inbound, api, positions, handled = env
    positions.advance("oc_1", 1_000, "om_1")
    backfill.connected = lambda: False
    inbound.mark_gap()
    await backfill.run()                                       # 断着时 60 秒兜底跑了一次
    await inbound.on_message(live("om_9", "断着时推来的"))
    assert first_seen(handled) == []                           # 还断着：继续攒，等连上后的那次补收
    backfill.connected = lambda: True
    await backfill.run()
    assert first_seen(handled) == ["om_9"]

async def test_connect_during_a_disconnected_backfill_keeps_holding(env):
    """第十九、二十轮审阅：断着时的兜底补收跑到一半连上了，连上后推来的 M3 要等下一轮补收取到 M2 之后再处理。"""
    from megent.channels.feishu.inbound import parse_raw
    backfill, inbound, api, positions, handled = env
    positions.advance("oc_1", 1_000, "om_1")
    state = {"up": False}
    backfill.connected = lambda: state["up"]
    inbound.mark_gap()
    async def connect_mid_run():
        state["up"] = True                                   # 这一轮补收还没返回，长连接连上了
        await inbound.on_message(parse_raw(raw("om_3", 3_000_000)))   # 连上后马上推来较新的 M3
    api.on_page = connect_mid_run
    await backfill.run()                                     # 这一轮取的列表停在连上之前，没有 M2
    assert first_seen(handled) == []                         # M3 原样攒着，不提前处理
    api.on_page = None
    api.history = [raw("om_2", 2_000_000), raw("om_3", 3_000_000)]   # 断线期间的 M2，下一轮才取得到
    await backfill.run()                                     # 连上后被叫醒的那次
    assert first_seen(handled) == ["om_2", "om_3"]           # 顺序对：M2 在 M3 前面

async def test_live_message_before_backfill_does_not_skip_gap(env):
    backfill, inbound, api, positions, handled = env
    from megent.channels.feishu.inbound import parse_raw
    positions.advance("oc_1", 1_000_000, "om_1")               # 处理到 M1
    inbound.mark_gap()                                          # 断线（on_reconnecting）
    api.history = [raw("om_1", 1_000_000), raw("om_2", 2_000_000), raw("om_3", 3_000_000)]
    await inbound.on_message(parse_raw(raw("om_3", 3_000_000)))   # 重连后、补收开始前，M3 先推到
    assert handled == []                                         # 先攒着
    assert positions.get("oc_1") == (1_000_000, "om_1")          # 实时消息不推进位置
    await backfill.run()
    assert first_seen(handled) == ["om_2", "om_3"]               # M2 没被跳过，而且排在 M3 前面
    assert positions.get("oc_1") == (3_000_000, "om_3")

async def test_live_messages_never_move_read_position(env):
    backfill, inbound, api, positions, handled = env
    from megent.channels.feishu.inbound import parse_raw
    positions.advance("oc_1", 1_000_000, "om_1")
    await inbound.on_message(parse_raw(raw("om_5", 5_000_000)))   # 没断线，实时消息直接处理
    assert first_seen(handled) == ["om_5"] and positions.get("oc_1") == (1_000_000, "om_1")
    api.history = [raw("om_4", 4_000_000), raw("om_5", 5_000_000)]
    await backfill.run()                                         # 60 秒一次的兜底补收
    assert first_seen(handled) == ["om_5", "om_4"]               # om_4 被兜底补回来，om_5 不重复
    assert positions.get("oc_1") == (5_000_000, "om_5")

async def test_backfill_failure_releases_held_messages(env):
    backfill, inbound, api, positions, handled = env
    from megent.channels.feishu.inbound import parse_raw
    positions.advance("oc_1", 1_000_000, "om_1")
    inbound.mark_gap()
    await inbound.on_message(parse_raw(raw("om_3", 3_000_000)))
    async def broken(*a, **kw): raise RuntimeError("list_messages failed")
    api.list_messages = broken
    with pytest.raises(RuntimeError):
        await backfill.run()
    assert first_seen(handled) == ["om_3"]                       # 攒下的放出来了，没有丢
    assert positions.get("oc_1") == (1_000_000, "om_1")          # 位置没动，下次补收从 M1 后面重来

async def test_same_file_message_live_and_backfill_at_once_downloads_once(env, home):
    """Task 25 审阅带过来的：实时那一路正在下载时，兜底补收取到同一条，不能再下一遍、留下没人管的副本。"""
    backfill, inbound, api, positions, handled = env
    gate = asyncio.Event(); calls = []
    async def slow_download(message_id, file_key):
        calls.append(file_key); await gate.wait(); return b"%PDF"
    api.download = slow_download
    from megent.channels.feishu.inbound import ParsedMessage
    import time
    m = ParsedMessage("om_f", "oc_1", "p2p", "ou_owner", "user", "file", "", "fk_1", "a.pdf", int(time.time() * 1000), None)
    live_task = asyncio.create_task(inbound.on_message(m))
    await asyncio.sleep(0.05)
    back_task = asyncio.create_task(inbound.on_message(m, from_backfill=True))
    await asyncio.sleep(0.05); gate.set()
    await asyncio.gather(live_task, back_task)
    assert calls == ["fk_1"] and first_seen(handled) == ["om_f"]
    left = list((home.home / "incoming").rglob("*")) if (home.home / "incoming").exists() else []
    assert [p for p in left if p.is_file()] == []                  # 原件删了，也没有多出来的副本

async def test_disconnect_while_draining_keeps_holding(env, tasks):
    """终审后加的：放攒下的消息途中又断线（mark_gap），放完不能就此不攒，否则重连后新来的会排到漏掉的前面。"""
    backfill, inbound, api, positions, handled = env
    from megent.channels.feishu.inbound import ParsedMessage
    import time
    async def download_then_drop(message_id, file_key):
        inbound.mark_gap()                                       # 下载附件的这几秒里，长连接断了
        return b"%PDF"
    api.download = download_then_drop
    now = int(time.time() * 1000)
    inbound.mark_gap()
    await inbound.on_message(ParsedMessage("om_f", "oc_1", "p2p", "ou_owner", "user", "file", "", "fk", "a.pdf", now, None))
    await inbound.release()                                      # 放出攒下的那条（它下载时又断了一次）
    await inbound.on_message(live("om_new", "重连后新来的", offset_ms=1000))
    assert first_seen(handled) == ["om_f"]                       # 新来的继续攒着，等下一次补收
