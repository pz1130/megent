# tests/channels/test_feishu_ws_stop.py
# 本机起一个假的飞书：一个 HTTP 接口回长连接地址，一个 websocket 服务记下现在连着几个。不连外网。
import asyncio, json, socket, threading, time, http.server
import pytest, websockets
from megent.channels.feishu.channel import FeishuChannel
from megent.outbox import OutboxStore

def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p

async def until(cond, timeout_s=30.0):
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        if cond(): return True
        await asyncio.sleep(0.05)
    return False

@pytest.fixture
async def fake_feishu():
    http_port, ws_port, active = free_port(), free_port(), set()
    class Endpoint(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length", 0)))
            body = json.dumps({"code": 0, "msg": "ok", "data": {
                "URL": f"ws://127.0.0.1:{ws_port}/?device_id=d1&service_id=1", "ClientConfig": None}}).encode()
            self.send_response(200); self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body))); self.end_headers(); self.wfile.write(body)
        def log_message(self, *a): pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", http_port), Endpoint)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    async def hold(conn):
        active.add(conn)
        try:
            await conn.wait_closed()
        finally:
            active.discard(conn)
    ws_srv = await websockets.serve(hold, "127.0.0.1", ws_port)
    yield f"http://127.0.0.1:{http_port}", active
    ws_srv.close(); srv.shutdown(); srv.server_close()

def make_channel(conn, settings, domain):
    from megent.cards import CardService
    from megent.outbox import Notifier
    async def push(*a): pass
    notifier = Notifier(conn, lambda: ["feishu"], push)
    return FeishuChannel(None, settings, CardService(conn, notifier, push), OutboxStore(conn),
                         app_id="cli_fake", app_secret_getter=lambda: "s", ws_domain=domain)

async def test_ws_stop_closes_connection_and_thread(conn, settings, fake_feishu):
    domain, active = fake_feishu
    a = make_channel(conn, settings, domain); a.start(asyncio.get_running_loop())
    assert await until(lambda: len(active) == 1)
    assert await until(lambda: a.connected) and a.disconnected_since is None     # 第一次连上就算连着（第十七轮审阅）
    assert await until(lambda: a.backfill_now.is_set())                         # 也马上叫了一次补收
    assert await a.stop() is True and await until(lambda: len(active) == 0, 5)
    assert a.connected is False and a.disconnected_since is not None
    b = make_channel(conn, settings, domain); b.start(asyncio.get_running_loop())   # 停掉一套后再起一套
    assert await until(lambda: len(active) == 1)
    assert await b.stop() is True and await until(lambda: len(active) == 0, 5)

async def test_ws_stop_right_after_start(conn, settings, fake_feishu):
    domain, active = fake_feishu
    c = make_channel(conn, settings, domain); c.start(asyncio.get_running_loop())
    assert await c.stop() is True
    await asyncio.sleep(0.5)
    assert len(active) == 0

async def test_ws_stop_closes_the_threads_event_loop(conn, settings, fake_feishu):
    """终审后加的：线程结束时关掉自己的事件循环和还开着的连接，不留到垃圾回收。"""
    domain, active = fake_feishu
    a = make_channel(conn, settings, domain); a.start(asyncio.get_running_loop())
    assert await until(lambda: len(active) == 1)
    assert await a.stop() is True
    assert a._ws_loop.is_closed() and a._ws._conn is None
