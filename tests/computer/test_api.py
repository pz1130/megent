# tests/computer/test_api.py
import asyncio
import json

import pytest

from megent.computer.api import Element, HelperComputer, HelperError, Window


async def _server(path, replies):
    """假助手：按顺序回 replies 里的字典（自动带上请求的 id）；收到 ping 先推一个 file 事件。"""
    async def handle(r, w):
        while line := await r.readline():
            req = json.loads(line)
            if req["op"] == "ping":
                w.write((json.dumps({"event": "file", "dir": "/d", "name": "a.pdf", "inode": 9}) + "\n").encode())
            rep = {"id": req["id"], **replies.pop(0)}
            w.write((json.dumps(rep) + "\n").encode())
            await w.drain()

    return await asyncio.start_unix_server(handle, path=str(path))


async def test_round_trip_and_events(tmp_path):
    sock = tmp_path / "c.sock"
    seen = []
    srv = await _server(sock, [{"ok": True, "version": "1", "screen": {"w": 1440, "h": 900, "scale": 2.0},
                                "perms": {"accessibility": True, "screen_recording": True, "input_monitoring": None}},
                               {"ok": False, "error": "stale_token", "detail": ""}])
    h = HelperComputer(sock, on_file=lambda d, n, i: seen.append((d, n, i)))
    info = await h.ping()
    assert info.screen_w == 1440 and info.accessibility and info.input_monitoring is None
    with pytest.raises(HelperError) as e:
        await h.click("old", 1, 1)
    assert e.value.code == "stale_token" and e.value.nothing_sent
    assert seen == [("/d", "a.pdf", 9)]
    await h.aclose()
    srv.close()


async def test_down_when_no_helper(tmp_path):
    h = HelperComputer(tmp_path / "missing.sock")
    with pytest.raises(HelperError) as e:
        await h.ping()
    assert e.value.code == "down" and e.value.nothing_sent


async def test_lost_after_request_written_is_not_nothing_sent(tmp_path):
    sock = tmp_path / "c.sock"

    async def drop(r, w):
        await r.readline()
        w.close()  # 收到请求后不回、直接断开

    srv = await asyncio.start_unix_server(drop, path=str(sock))
    h = HelperComputer(sock, timeout=2.0)
    with pytest.raises(HelperError) as e:
        await h.click("t", 1, 1)
    assert e.value.code == "lost" and not e.value.nothing_sent
    await h.aclose()
    srv.close()


async def test_drain_failure_after_write_is_lost(tmp_path, monkeypatch):
    sock = tmp_path / "c.sock"

    async def hold_open(r, w):
        await asyncio.sleep(5)

    srv = await asyncio.start_unix_server(hold_open, path=str(sock))
    h = HelperComputer(sock, timeout=2.0)
    await h._connect()  # 先连上

    async def boom():
        raise ConnectionResetError("gone after write")

    monkeypatch.setattr(h._writer, "drain", boom)
    with pytest.raises(HelperError) as e:
        await h.click("t", 1, 1)
    assert e.value.code == "lost" and not e.value.nothing_sent
    await h.aclose()
    srv.close()


def test_interrupted_is_not_nothing_sent():
    assert not HelperError("interrupted").nothing_sent and HelperError("human_active").nothing_sent


async def test_timeout(tmp_path):
    sock = tmp_path / "c.sock"

    async def silent(r, w):
        await r.readline()
        await asyncio.sleep(5)

    srv = await asyncio.start_unix_server(silent, path=str(sock))
    h = HelperComputer(sock, timeout=0.2)
    with pytest.raises(HelperError) as e:
        await h.windows()
    assert e.value.code == "timeout" and not e.value.nothing_sent
    await h.aclose()
    srv.close()


async def test_on_connect_handshake_runs_before_queued_calls(tmp_path):
    sock = tmp_path / "c.sock"
    ops = []

    async def handle(r, w):
        while line := await r.readline():
            req = json.loads(line)
            ops.append(req["op"])
            if req["op"] == "ping":
                rep = {"id": req["id"], "ok": True, "version": "1", "instance": "inst-1",
                       "screen": {"w": 1440, "h": 900, "scale": 2.0},
                       "perms": {"accessibility": True, "screen_recording": True, "input_monitoring": True}}
            else:
                rep = {"id": req["id"], "ok": True, "windows": []}
            w.write((json.dumps(rep) + "\n").encode())
            await w.drain()

    srv = await asyncio.start_unix_server(handle, path=str(sock))

    async def on_conn(info):
        assert info.instance == "inst-1"
        await h.set_token("tok-1")

    h = HelperComputer(sock, on_connect=on_conn)
    assert await h.windows() == []
    assert ops == ["ping", "set_token", "windows"]
    await h.aclose()
    srv.close()


async def test_fake_enforces_token_and_human():
    from tests.computer.fakes import FakeComputer
    c = FakeComputer()
    await c.set_token("t1")
    with pytest.raises(HelperError):
        await c.click("t0", 1, 1)
    c.idle = 1.0
    with pytest.raises(HelperError) as e:
        await c.click("t1", 1, 1)
    assert e.value.code == "human_active" and c.events == []
    c.idle = 10.0
    await c.click("t1", 10, 20)
    assert c.events == [("click", {"x": 10, "y": 20, "button": "left", "count": 1})]


async def test_fake_capture_and_element_at():
    from tests.computer.fakes import FakeComputer
    c = FakeComputer()
    c.windows_list = [Window(1, 100, "com.google.Chrome", "Main", "normal", 10, 20, 100, 50, 0)]
    c.elements_by_window = {
        1: [
            Element("other", "outer", 0, 0, 100, 100, 1),
            Element("button", "inner", 10, 10, 20, 20, 1),
        ]
    }
    el = await c.element_at(15, 15)
    assert el is not None and el.label == "inner"
    shot = await c.capture([1])
    assert shot.origin_x == 10 and shot.origin_y == 20
    assert shot.width == 200 and shot.height == 100 and c.captured == [[1]]
