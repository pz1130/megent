# tests/channels/test_keeper.py
import asyncio
from megent.channels.keeper import ChannelKeeper

class Fake:
    """build 可以卡在 gate 上，模拟长连接起到一半；记下建过哪几套、拆过哪几套、现在有哪几套在跑。
    每一套是 (编号, 建的时候读到的凭据)。"""
    def __init__(self):
        self.enabled, self.creds, self.ready, self.teardown_ok = True, "secret-1", True, True
        self.gate = None; self.built, self.torn, self.running = [], [], set()
    async def build(self):
        if self.gate:
            await self.gate.wait()
        if not self.ready:
            return None                                    # 例如钥匙串锁着、Secret 被删了
        ch = (len(self.built) + 1, self.creds); self.built.append(ch); self.running.add(ch); return ch
    async def teardown(self, ch):
        self.torn.append(ch)
        if self.teardown_ok:
            self.running.discard(ch)
        return self.teardown_ok
    def keeper(self):
        return ChannelKeeper("feishu", lambda: self.enabled, self.build, self.teardown)

async def test_keeper_starts_channel_once_dependencies_recover():
    f = Fake(); f.ready = False; k = f.keeper()
    assert await k.ensure() is False and k.not_running() is True and k.channel is None
    f.ready = True                                    # Alex 在 Mac mini 上点了"允许"
    assert await k.ensure() is True and k.not_running() is False and k.channel == f.built[0]
    assert await k.ensure() is True and len(f.built) == 1          # 已经在跑，不重复建

async def test_keeper_disabled_channel_is_not_a_problem():
    async def build(): raise AssertionError("should not build a disabled channel")
    k = ChannelKeeper("feishu", lambda: False, build)
    assert await k.ensure() is False and k.not_running() is False

async def test_keeper_build_error_and_drop():
    calls = {"n": 0}; torn = []
    async def build():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("keychain locked")
        return "channel"
    async def teardown(ch):
        torn.append(ch); return True
    k = ChannelKeeper("feishu", lambda: True, build, teardown)
    assert await k.ensure() is False                   # 建的时候出错：不往外抛，下次再试
    assert await k.ensure() is True
    await k.drop()
    assert torn == ["channel"] and k.channel is None and k.not_running() is True

async def test_drop_waits_for_inflight_build_then_tears_it_down():
    f = Fake(); f.gate = asyncio.Event(); k = f.keeper()
    starting = asyncio.create_task(k.ensure())
    await asyncio.sleep(0.01)                          # 正在建
    f.enabled = False                                  # Alex 在客户端关掉了飞书
    dropping = asyncio.create_task(k.drop())
    await asyncio.sleep(0.01)
    assert not dropping.done()                         # 关闭要等正在建的那一次，不能看到"现在没有"就返回
    f.gate.set()
    assert await starting is False
    await dropping
    assert f.running == set() and k.channel is None and k.not_running() is False

async def test_concurrent_ensure_builds_once():
    f = Fake(); f.gate = asyncio.Event(); k = f.keeper()
    a = asyncio.create_task(k.ensure()); b = asyncio.create_task(k.ensure())
    await asyncio.sleep(0.01); f.gate.set()
    assert await a is True and await b is True
    assert len(f.built) == 1 and len(f.running) == 1
    await k.drop()
    assert f.running == set()                          # 只有一套，关掉就全没了

async def test_reconfigure_rebuilds_with_new_credentials():
    f = Fake(); k = f.keeper()
    assert await k.ensure() is True and k.channel[1] == "secret-1"
    f.creds = "secret-2"                               # Alex 填了新的 App Secret
    assert await k.ensure() is True and k.channel[1] == "secret-1"   # 光 ensure 不会换：原来的问题就在这
    assert await k.reconfigure() is True
    assert k.channel[1] == "secret-2" and f.running == {k.channel}  # 旧的拆了，只剩新的
    f.ready = False                                    # Alex 删掉了 App Secret：新的建不起来
    assert await k.reconfigure() is False
    assert f.running == set() and k.channel is None and k.not_running() is True   # 旧的也停了，首页会报

async def test_config_change_during_build_discards_stale_instance():
    f = Fake(); f.gate = asyncio.Event(); k = f.keeper()
    first = asyncio.create_task(k.ensure())
    await asyncio.sleep(0.01)                          # 正在按旧配置建
    second = asyncio.create_task(k.reconfigure())      # 这时改了凭据
    await asyncio.sleep(0.01); f.gate.set()
    assert await first is False and await second is True
    assert len(f.built) == 2 and f.built[0] in f.torn and f.running == {f.built[1]}

async def test_unconfirmed_teardown_blocks_new_build():
    f = Fake(); k = f.keeper()
    await k.ensure(); f.teardown_ok = False
    assert await k.reconfigure() is False and len(f.built) == 1      # 旧的没确认停掉，不建第二套
    f.teardown_ok = True
    assert await k.ensure() is True and len(f.built) == 2 and len(f.running) == 1

async def test_dead_instance_is_rebuilt():
    f = Fake(); dead = set()
    k = ChannelKeeper("feishu", lambda: f.enabled, f.build, f.teardown, alive=lambda ch: ch not in dead)
    assert await k.ensure() is True
    first = k.channel
    dead.add(first)                                    # 例如发送循环意外退出了，实例还在，但已经不干活
    assert await k.ensure() is True and k.channel != first
    assert first in f.torn and f.running == {k.channel}

async def test_close_stops_and_never_rebuilds():
    f = Fake(); k = f.keeper()
    await k.ensure(); await k.close()
    assert f.running == set() and await k.ensure() is False
    assert len(f.built) == 1 and k.not_running() is False

async def test_cancelled_teardown_is_still_tracked():
    """终审后加的：拆到一半被取消（例如客户端断开），那一套不能从清单里消失，否则会再建出第二套。"""
    f = Fake(); k = f.keeper()
    await k.ensure()
    gate = asyncio.Event(); real = f.teardown
    async def stuck(ch):
        await gate.wait(); return await real(ch)
    k._teardown = stuck
    dropping = asyncio.create_task(k.drop())
    await asyncio.sleep(0.01); dropping.cancel()
    await asyncio.gather(dropping, return_exceptions=True)
    gate.set()
    assert await k.ensure() is True                     # 先把那一套确认拆掉，再建新的
    assert f.built[0] in f.torn and f.running == {f.built[1]}
