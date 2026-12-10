import asyncio, os, signal, subprocess, sys, textwrap, time
import pytest
from megent.keychain import Keychain, KeychainLocked, KeychainPending, KnownSecrets

def fake_helper(code: str) -> list[str]:
    """起真的小助手进程，把 keyring_get / keyring_set / keyring_delete 换成 code 里定义的
    get(service, name) / set(service, name, value) / delete(service, name)，定义了哪个换哪个。"""
    tail = ("\nimport megent.keychain_helper as h\n"
            "for _n in ('get', 'set', 'delete'):\n"
            "    if _n in globals(): setattr(h, 'keyring_' + _n, globals()[_n])\n"
            "h.main()\n")
    return [sys.executable, "-c", textwrap.dedent(code) + tail]

HANG = fake_helper("""
    import time
    def get(s, n):
        time.sleep(600)                 # 弹着"允许访问"的对话框，没人点
""")
STORE = fake_helper("""
    def get(s, n):
        return {"model:anthropic": "sk-real-value-123456"}.get(n)
""")

def gone(pid: int, within: float) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False

async def test_roundtrip(keychain):
    await keychain.set("model:anthropic", "v1")
    assert await keychain.get("model:anthropic") == "v1"
    await keychain.delete("model:anthropic")
    assert await keychain.get("model:anthropic") is None

async def test_delete_missing_is_quiet(keychain):
    await keychain.delete("never-set")

async def test_values_skips_missing(keychain):
    await keychain.set("a", "1111111111")
    assert await keychain.values(["a", "b"]) == ["1111111111"]

async def test_get_times_out_as_locked():
    k = Keychain(service="MEgent-test-lock", timeout_s=0.3, helper_argv=HANG)
    t0 = time.monotonic()
    with pytest.raises(KeychainLocked):
        await k.get("x")
    assert time.monotonic() - t0 < 1.5
    await k.aclose()

async def test_locked_keychain_does_not_block_event_loop():
    k = Keychain(service="MEgent-test-lock", timeout_s=0.5, helper_argv=HANG)
    ticks = 0
    async def ticker():
        nonlocal ticks
        while True:
            ticks += 1; await asyncio.sleep(0.05)
    tk = asyncio.create_task(ticker())
    with pytest.raises(KeychainLocked):
        await k.get("x")
    tk.cancel()
    assert ticks >= 5              # 等钥匙串的 0.5 秒里，别的协程照常在跑
    await k.aclose()

async def test_calls_fail_fast_while_previous_is_stuck():
    k = Keychain(service="MEgent-test-lock", timeout_s=0.3, helper_argv=HANG)
    with pytest.raises(KeychainPending):                     # 发出去了、结果未知
        await k.get("x")
    t0 = time.monotonic()
    with pytest.raises(KeychainLocked) as ei:
        await k.get("y")
    assert not isinstance(ei.value, KeychainPending)         # 这次根本没发出去：确定没做
    assert time.monotonic() - t0 < 0.1
    await k.aclose()

async def test_late_set_and_delete_are_reported_through_on_late():
    """第十四轮审阅：超时后小助手照样在做；Alex 点了允许，写入、删除晚到地完成，要告诉控制服务补做后面的事。"""
    slow = fake_helper("""
        import time
        def set(s, n, v):
            time.sleep(0.8)              # 弹着对话框，过一会儿 Alex 点了允许
        def delete(s, n):
            time.sleep(0.8)
    """)
    ks = KnownSecrets(); late = []; got = asyncio.Event()
    k = Keychain(service="MEgent-test-x", timeout_s=0.3, on_value=ks.add, helper_argv=slow)
    async def on_late(op, name, ok):
        late.append((op, name, ok)); got.set()
    k.on_late = on_late
    with pytest.raises(KeychainPending):
        await k.set("feishu:app_secret", "fs-secret-abcdefgh")
    assert ks.values() == ["fs-secret-abcdefgh"]             # 结果还不知道，先登记脱敏
    await asyncio.wait_for(got.wait(), 3)
    assert late == [("set", "feishu:app_secret", True)]
    got.clear()
    with pytest.raises(KeychainPending):
        await k.delete("feishu:app_secret")
    await asyncio.wait_for(got.wait(), 3)
    assert late[-1] == ("delete", "feishu:app_secret", True)
    await k.aclose()

def test_process_exits_promptly_after_lock_timeout():
    """第十二轮审阅：原来用线程，超时报了、主函数也返回了，进程却一直不退出。"""
    script = textwrap.dedent(f"""
        import asyncio
        from megent.keychain import Keychain, KeychainLocked
        async def main():
            k = Keychain(service="MEgent-test-lock", timeout_s=0.3, helper_argv={HANG!r})
            try:
                await k.get("x")
            except KeychainLocked:
                print("reported", k.helper_pid, flush=True)     # 故意不调 aclose：忘了调也不能挂住
        asyncio.run(main())
    """)
    t0 = time.monotonic()
    r = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=10)
    assert r.returncode == 0 and time.monotonic() - t0 < 5
    word, pid = r.stdout.split()
    assert word == "reported"
    if not gone(int(pid), 3):                                # 控制服务这边一退出，小助手也跟着走
        os.kill(int(pid), signal.SIGKILL)
        pytest.fail("keychain helper outlived its parent")

async def test_aclose_kills_stuck_helper():
    k = Keychain(service="MEgent-test-lock", timeout_s=0.3, helper_argv=HANG)
    with pytest.raises(KeychainLocked):
        await k.get("x")
    pid = k.helper_pid
    await k.aclose()
    assert gone(pid, 1)
    await k.aclose()                                         # 重复调不报错

async def test_dead_helper_is_restarted():
    k = Keychain(service="MEgent-test-x", helper_argv=STORE)
    assert await k.get("model:anthropic") == "sk-real-value-123456"
    first = k.helper_pid
    os.kill(first, signal.SIGKILL)
    assert gone(first, 1)
    await asyncio.sleep(0.1)                                 # 读任务发现输出结束
    assert await k.get("model:anthropic") == "sk-real-value-123456"
    assert k.helper_pid != first
    await k.aclose()

class _Kc:
    def __init__(self, data, locked=False): self.data, self.locked = data, locked
    async def values(self, names):
        if self.locked:
            raise KeychainLocked("values")
        return [self.data[n] for n in names if n in self.data]

async def test_values_read_are_registered_for_redaction():
    ks = KnownSecrets(); k = Keychain(service="MEgent-test-x", on_value=ks.add, helper_argv=STORE)
    assert await k.get("model:anthropic") == "sk-real-value-123456"
    assert ks.values() == ["sk-real-value-123456"]          # 读到就登记，不等下一次自检
    await k.aclose()

async def test_recovery_after_lock_refreshes_known_secrets():
    slow_first = fake_helper("""
        import time
        STORE = {"model:anthropic": "sk-real-value-123456", "feishu:app_secret": "fs-secret-abcdefgh"}
        calls = [0]
        def get(s, n):
            calls[0] += 1
            if calls[0] == 1:
                time.sleep(1.0)          # 启动时弹着对话框，过一会儿 Alex 点了允许
            return STORE.get(n)
    """)
    ks = KnownSecrets(); refreshed = asyncio.Event()
    k = Keychain(service="MEgent-test-x", timeout_s=0.3, on_value=ks.add, helper_argv=slow_first)
    async def on_recovered():
        await ks.refresh(k, ["model:anthropic", "feishu:app_secret"]); refreshed.set()
    k.on_recovered = on_recovered
    with pytest.raises(KeychainLocked):
        await k.get("feishu:app_secret")                     # 启动时锁着
    await asyncio.sleep(1.2)                                 # 卡住的那次返回了
    assert await k.get("feishu:app_secret") == "fs-secret-abcdefgh"   # 飞书重建时读到
    await asyncio.wait_for(refreshed.wait(), 2)              # 解锁后马上补齐，不等 10 分钟一次的自检
    assert sorted(ks.values()) == ["fs-secret-abcdefgh", "sk-real-value-123456"]
    await k.aclose()

async def test_clicking_allow_while_idle_triggers_recovery_right_away():
    """第十八轮审阅：Alex 去 Mac mini 点了允许、之后一直没有新的钥匙串调用，也要马上补清单、重跑自检。"""
    slow_first = fake_helper("""
        import time
        STORE = {"model:anthropic": "sk-real-value-123456", "feishu:app_secret": "fs-secret-abcdefgh"}
        calls = [0]
        def get(s, n):
            calls[0] += 1
            if calls[0] == 1:
                time.sleep(1.0)          # 弹着对话框，过一会儿 Alex 点了允许
            return STORE.get(n)
    """)
    ks = KnownSecrets(); recovered = asyncio.Event()
    k = Keychain(service="MEgent-test-x", timeout_s=0.3, on_value=ks.add, helper_argv=slow_first)
    async def on_recovered():
        await ks.refresh(k, ["model:anthropic", "feishu:app_secret"]); recovered.set()
    k.on_recovered = on_recovered
    with pytest.raises(KeychainPending):
        await k.get("feishu:app_secret")                     # 启动自检时锁着
    await asyncio.wait_for(recovered.wait(), 3)              # 晚到的成功回答一到就触发，不等下一次调用
    assert sorted(ks.values()) == ["fs-secret-abcdefgh", "sk-real-value-123456"]
    await k.aclose()

async def test_refresh_keeps_values_added_while_it_was_reading():
    """第十五轮审阅：自检刷新旧的 A、B 期间保存了新的 C，刷新完成后 C 不能被冲掉。"""
    gate = asyncio.Event()
    class SlowKc:
        async def values(self, names):
            await gate.wait()                                # 正在读 A、B
            return ["old-secret-AAAA1111", "old-secret-BBBB2222"]
    ks = KnownSecrets()
    r = asyncio.create_task(ks.refresh(SlowKc(), ["model:a", "model:b"]))
    await asyncio.sleep(0.05)
    ks.add("mailcode-CCCC3333")                              # 这时 Alex 保存了邮箱授权码
    gate.set()
    assert await r is True
    assert sorted(ks.values()) == ["mailcode-CCCC3333", "old-secret-AAAA1111", "old-secret-BBBB2222"]

async def test_refresh_never_drops_a_value_whose_name_was_not_listed_yet():
    """secret.set 先登记、再写钥匙串、最后才记名字；刷新恰好在中间开始，名单里还没有这个名字，也不能把值冲掉。"""
    class Kc:
        async def values(self, names): return ["old-secret-AAAA1111"]
    ks = KnownSecrets()
    ks.add("mailcode-CCCC3333")                              # 已登记，名字还没进 secrets.names
    assert await ks.refresh(Kc(), ["model:a"]) is True
    assert sorted(ks.values()) == ["mailcode-CCCC3333", "old-secret-AAAA1111"]

async def test_known_secrets_refresh_add_and_keep_on_lock():
    ks = KnownSecrets()
    assert ks.values() == []
    assert await ks.refresh(_Kc({"feishu:app_secret": "fs-1234567890"}), ["feishu:app_secret"]) is True
    assert ks.values() == ["fs-1234567890"]
    ks.add("sk-new-1234567890")
    assert sorted(ks.values()) == ["fs-1234567890", "sk-new-1234567890"]
    assert await ks.refresh(_Kc({}, locked=True), ["feishu:app_secret"]) is False
    assert sorted(ks.values()) == ["fs-1234567890", "sk-new-1234567890"]     # 锁着时保留原来的

async def test_answer_arriving_on_the_timeout_tick_is_not_lost(monkeypatch):
    """回答和超时落在同一拍：不能留下一个永远清不掉的卡住标记。"""
    class FakeStdin:
        def write(self, b): pass
        async def drain(self): pass
    class FakeProc:
        returncode = None; pid = 1; stdin = FakeStdin()
    k = Keychain(service="MEgent-test-x", timeout_s=0.2)
    async def ensure():
        k._proc = FakeProc()
        k._reader = asyncio.get_running_loop().create_future()
    k._ensure_helper = ensure
    loop = asyncio.get_running_loop()
    real_wait_for = asyncio.wait_for
    async def wf(aw, t):
        loop.call_later(t, lambda: k._on_response({"id": k._next_id, "ok": True, "value": "v-123456789"}))
        return await real_wait_for(aw, t)
    monkeypatch.setattr(asyncio, "wait_for", wf)
    assert await k.get("x") == "v-123456789"
    assert k._stuck is None
    monkeypatch.setattr(asyncio, "wait_for", real_wait_for)
    async def answer_soon():
        await asyncio.sleep(0.05)
        k._on_response({"id": k._next_id, "ok": True, "value": "v2-123456789"})
    asyncio.create_task(answer_soon())
    assert await k.get("y") == "v2-123456789"          # 下一次调用照常
