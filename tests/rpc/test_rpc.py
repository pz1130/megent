# tests/rpc/test_rpc.py
import asyncio, os, socket
import pytest
from megent.rpc.protocol import RpcError, METHOD_NOT_FOUND, UNAUTHORIZED, STALE_LEASE, INTERNAL, INVALID_REQUEST, MAX_LINE
from megent.rpc.server import RpcServer, Principal
from megent.rpc.client import RpcClient
from megent.rpc.peer import peer_info
from megent.tasks.store import StaleLease

class AllowAs:
    def __init__(self, kind): self.kind = kind
    async def authorize(self, peer): return Principal(kind=self.kind, pid=peer.pid)

class DenyAll:
    async def authorize(self, peer): return None

async def h_echo(p, params): return params
async def h_boom(p, params): raise ValueError("secret detail")
async def h_rpc(p, params): raise RpcError(-32602, "bad")
async def h_stale(p, params): raise StaleLease()

HANDLERS = {"echo": h_echo, "boom": h_boom, "rpcerr": h_rpc, "stale": h_stale, "secret": h_echo}
ALLOWED = {"client": frozenset({"echo", "boom", "rpcerr", "stale", "nope"})}

@pytest.fixture
async def server(tmp_path):
    srv = RpcServer(tmp_path / "run" / "s.sock", HANDLERS, AllowAs("client"), ALLOWED)
    await srv.start(); yield srv; await srv.close()

@pytest.fixture
async def client(server):
    c = await RpcClient.connect(server.socket_path); yield c; await c.close()

async def test_call_roundtrip(client):
    assert await client.call("echo", {"x": "中文"}) == {"x": "中文"}

async def test_unknown_method(client):
    with pytest.raises(RpcError) as ei:
        await client.call("nope", {})
    assert ei.value.code == METHOD_NOT_FOUND

async def test_method_not_allowed_for_kind(client):
    with pytest.raises(RpcError) as ei:
        await client.call("secret", {})
    assert ei.value.code == UNAUTHORIZED

async def test_error_mapping(client):
    with pytest.raises(RpcError) as e1: await client.call("rpcerr", {})
    with pytest.raises(RpcError) as e2: await client.call("stale", {})
    with pytest.raises(RpcError) as e3: await client.call("boom", {})
    assert e1.value.code == -32602 and e2.value.code == STALE_LEASE
    assert e3.value.code == INTERNAL and "secret detail" not in e3.value.message

async def test_oversized_line_disconnects_only_that_connection(server, client):
    r, w = await asyncio.open_unix_connection(str(server.socket_path))
    w.write(b"x" * (MAX_LINE + 10) + b"\n"); await w.drain()
    assert await asyncio.wait_for(r.read(), 5) == b""
    assert await client.call("echo", {"ok": 1}) == {"ok": 1}

async def test_large_messages_both_directions(client):
    big = "长" * 400_000                                   # 约 1.2 MB，远超 asyncio 默认的一行 64 KiB
    assert (await client.call("echo", {"x": big}))["x"] == big

async def test_oversized_response_becomes_error_and_connection_survives(tmp_path):
    async def h_huge(p, params): return "x" * (MAX_LINE + 10)
    srv = RpcServer(tmp_path / "run" / "h.sock", {"huge": h_huge, "echo": h_echo}, AllowAs("client"),
                    {"client": frozenset({"huge", "echo"})})
    await srv.start(); c = await RpcClient.connect(srv.socket_path)
    with pytest.raises(RpcError) as ei:
        await c.call("huge", timeout=60)
    assert ei.value.code == INTERNAL and not c.closed.is_set()
    assert await c.call("echo", {"ok": 1}) == {"ok": 1}                # 连接还能用
    await c.close(); await srv.close()

async def test_notify_never_hangs_or_raises_on_a_stuck_client(tmp_path):
    import time
    srv = RpcServer(tmp_path / "n.sock", HANDLERS, AllowAs("client"), ALLOWED); await srv.start()
    r, w = await asyncio.open_unix_connection(str(srv.socket_path))         # 连上以后一个字节也不读
    for _ in range(100):
        if srv.connection_count() == 1:
            break
        await asyncio.sleep(0.02)
    big = {"x": "y" * (1024 * 1024)}
    t0 = time.monotonic()
    for _ in range(40):                                                     # 40 MiB，远超套接字缓冲区
        await asyncio.wait_for(srv.notify({"client"}, "home.changed", big), 5)   # 每次都按时返回、不抛
        if srv.connection_count() == 0:
            break
    assert srv.connection_count() == 0 and time.monotonic() - t0 < 10       # 卡住的那条被关掉
    w.close()
    await srv.notify({"client"}, "home.changed", {})                        # 没有连接、刚断开：都不抛
    await srv.close()

async def test_client_refuses_oversized_request_and_connection_survives(client):
    with pytest.raises(RpcError) as ei:
        await client.call("echo", {"x": "x" * (MAX_LINE + 10)})
    assert ei.value.code == INVALID_REQUEST and not client.closed.is_set()
    assert await client.call("echo", {"ok": 1}) == {"ok": 1}             # 没发出去，连接还能用

async def test_server_refuses_too_long_socket_path_clearly(tmp_path):
    from megent.rpc.server import MAX_SOCKET_PATH_BYTES
    deep = tmp_path / ("d" * 120) / "client.sock"
    with pytest.raises(ValueError, match="socket path too long"):
        await RpcServer(deep, HANDLERS, AllowAs("client"), ALLOWED).start()
    assert MAX_SOCKET_PATH_BYTES == 103 and not deep.parent.exists()

async def test_client_drops_oversized_line(tmp_path):
    path = tmp_path / "raw.sock"
    async def raw_server(r, w):                                         # 一个不守规矩的服务端：直接发超长的一行
        await r.readline(); w.write(b"x" * (MAX_LINE + 10) + b"\n"); await w.drain()
    srv = await asyncio.start_unix_server(raw_server, path=str(path))
    c = await RpcClient.connect(path)
    with pytest.raises(ConnectionError):
        await c.call("anything", timeout=60)
    assert c.closed.is_set()
    await c.close(); srv.close()

async def test_unauthorized_peer_disconnected(tmp_path):
    srv = RpcServer(tmp_path / "d.sock", HANDLERS, DenyAll(), ALLOWED); await srv.start()
    c = await RpcClient.connect(srv.socket_path)
    with pytest.raises(ConnectionError):
        await asyncio.wait_for(c.call("echo", {}), 5)
    await srv.close()

async def test_socket_and_dir_permissions(server):
    assert server.socket_path.stat().st_mode & 0o777 == 0o600
    assert server.socket_path.parent.stat().st_mode & 0o777 == 0o700

async def test_notify_reaches_client(server, client):
    await client.call("echo", {})                      # 确保已连上
    await server.notify({"client"}, "home.changed", {"n": 1})
    msg = await asyncio.wait_for(client.notifications.get(), 5)
    assert msg == {"method": "home.changed", "params": {"n": 1}}

async def test_pending_calls_fail_when_server_closes(tmp_path):
    async def h_hang(p, params): await asyncio.sleep(60)
    srv = RpcServer(tmp_path / "h.sock", {"hang": h_hang}, AllowAs("client"), {"client": frozenset({"hang"})})
    await srv.start(); c = await RpcClient.connect(srv.socket_path)
    task = asyncio.create_task(c.call("hang", {}))
    await asyncio.sleep(0.2); await srv.close()
    with pytest.raises(ConnectionError):
        await asyncio.wait_for(task, 5)
    assert c.closed.is_set()

def test_peer_info_of_socketpair():
    a, b = socket.socketpair(socket.AF_UNIX)
    p = peer_info(a)
    assert p.pid == os.getpid() and len(p.audit_token) == 32

async def test_handlers_cancelled_when_peer_disconnects(tmp_path):
    started, cancelled = asyncio.Event(), asyncio.Event()
    async def h_slow(p, params):
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set(); raise
    srv = RpcServer(tmp_path / "x.sock", {"slow": h_slow}, AllowAs("client"), {"client": frozenset({"slow"})},
                    cancel_on_disconnect=frozenset({"slow"}))
    await srv.start(); c = await RpcClient.connect(srv.socket_path)
    pending = asyncio.create_task(c.call("slow", {}))
    await asyncio.wait_for(started.wait(), 5)
    await c.close()                                   # 对方走了（agent 进程被杀也是这样）
    await asyncio.wait_for(cancelled.wait(), 5)       # 列在 cancel_on_disconnect 里的处理器被取消
    with pytest.raises(ConnectionError):
        await pending
    await srv.close()

async def test_other_handlers_finish_after_peer_disconnects(tmp_path):
    started, finished = asyncio.Event(), asyncio.Event()
    async def h_must_finish(p, params):               # 像 stop.all：开始了就要做完
        started.set(); await asyncio.sleep(0.3); finished.set(); return {}
    srv = RpcServer(tmp_path / "y.sock", {"stop.all": h_must_finish}, AllowAs("client"),
                    {"client": frozenset({"stop.all"})})
    await srv.start(); c = await RpcClient.connect(srv.socket_path)
    pending = asyncio.create_task(c.call("stop.all", {}))
    await asyncio.wait_for(started.wait(), 5)
    await c.close()                                   # 客户端窗口被关掉
    with pytest.raises(ConnectionError):
        await pending
    await asyncio.wait_for(finished.wait(), 5)        # 控制服务这边照样做完
    await srv.close()
