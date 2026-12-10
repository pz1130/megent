import asyncio
import json

import httpx
import pytest

from megent.connectors.mcp import McpError, McpGone, McpTimeout, McpUnauthorized
from megent.connectors.remote import RemoteSession
from megent.net.fetch import SafeFetch
from tests.connectors.fake_remote import FakeRemote

URL = "https://mcp.example/mcp"


def session(fake, token=None, **kw):
    async def resolve(host, port):
        return ["93.184.216.34"]

    fetch = SafeFetch(resolver=resolve, transport=httpx.MockTransport(fake.handler))

    async def headers():
        return {"authorization": f"Bearer {token}"} if token else {}

    return RemoteSession(URL, fetch, headers, **kw)


async def test_json_mode_list_and_call():
    fake = FakeRemote("json")
    s = session(fake)
    await s.start()
    assert [t["name"] for t in await s.list_tools()] == ["search", "create"]
    res = await s.call("create", {"title": "周报"})
    assert res["content"][0]["text"] == 'ok {"title": "周报"}' and fake.calls == [{"name": "create", "arguments": {"title": "周报"}}]


async def test_sse_heartbeats_notifications_and_server_requests():
    extra = [
        b": ping\n\n",
        b'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress","params":{}}\n\n',
        b'event: message\ndata: {"jsonrpc":"2.0","id":"srv-1","method":"sampling/createMessage","params":{}}\n\n',
        b'event: message\ndata: [{"jsonrpc":"2.0","id":999,"result":{}}]\n\n',
    ]
    fake = FakeRemote("sse", sse_extra=extra)
    s = session(fake)
    await s.start()
    res = await s.call("search", {"q": "x"})
    assert res["content"][0]["text"].startswith("ok")
    assert fake.server_request_answers and fake.server_request_answers[0]["error"]["code"] == -32601


async def test_long_sse_call_with_heartbeats_ok():
    fake = FakeRemote("sse", heartbeat_every_s=0.05, slow_s=0.5)
    s = session(fake, idle_s=0.2, call_timeout_s=5)
    fake.slow_s = 0.0
    await s.start()
    fake.slow_s = 0.5
    assert (await s.call("search", {}))["content"]


async def test_idle_too_long_is_unknown_and_cancel_sent():
    fake = FakeRemote("sse")
    s = session(fake, idle_s=0.1, call_timeout_s=5)
    await s.start()
    fake.slow_s = 0.5
    with pytest.raises(McpTimeout):
        await s.call("create", {"title": "x"})
    assert fake.cancelled and fake.cancelled[0]["reason"] == "timeout"
    assert len(fake.calls) == 1
    await asyncio.sleep(0.6)
    assert len(fake.calls) == 1


async def test_drop_midway_is_gone_not_resent():
    fake = FakeRemote("sse")
    s = session(fake)
    await s.start()
    fake.drop_after_head = True
    with pytest.raises(McpGone):
        await s.call("create", {"title": "x"})
    assert len(fake.calls) == 1


@pytest.mark.parametrize("status", [500, 502, 504])
async def test_5xx_after_call_sent_is_unknown_not_failed(status):
    fake = FakeRemote("json")
    s = session(fake)
    await s.start()
    fake.fail_after_commit = status
    with pytest.raises(McpGone):
        await s.call("create", {"title": "x"})
    assert len(fake.calls) == 1


async def test_5xx_on_list_is_plain_error():
    fake = FakeRemote("json")
    s = session(fake)
    await s.start()

    fake.fail_methods = {"tools/list": 502}
    with pytest.raises(McpError):
        await s.list_tools()


async def test_message_too_big():
    big = b"event: message\ndata: " + b"x" * 300 + b"\n\n"
    fake = FakeRemote("sse", sse_extra=[big])
    s = session(fake, message_max=200)
    with pytest.raises(McpGone):
        await s.start()


async def test_401_raises_unauthorized_with_header():
    fake = FakeRemote("json", token="T")
    s = session(fake, token=None)
    with pytest.raises(McpUnauthorized) as e:
        await s.start()
    assert "resource_metadata" in e.value.www_authenticate


async def test_session_expired_call_not_retried_list_reinitializes():
    fake = FakeRemote("json")
    s = session(fake)
    await s.start()
    fake.expired = True
    with pytest.raises(McpError):
        await s.call("create", {})
    assert fake.calls == []
    assert [t["name"] for t in await s.list_tools()] == ["search", "create"]


async def test_legacy_sse_endpoint_must_be_same_origin():
    async def handler(req):
        if req.method == "POST" and req.url.path == "/mcp":
            return httpx.Response(405)
        if req.method == "GET":
            async def stream():
                yield b"event: endpoint\ndata: https://other.example/messages\n\n"
                await asyncio.sleep(5)
            return httpx.Response(200, content=stream(), headers={"content-type": "text/event-stream"})
        raise AssertionError("must not post to another origin")

    async def resolve(host, port):
        return ["93.184.216.34"]

    async def headers():
        return {"authorization": "Bearer T"}

    s = RemoteSession(URL, SafeFetch(resolver=resolve, transport=httpx.MockTransport(handler)), headers, idle_s=1)
    with pytest.raises(McpError) as e:
        await s.start()
    assert "another origin" in str(e.value)


async def test_host_routes_remote_and_records_last_called(conn, home, settings, tmp_path):
    from megent.connectors.host import ConnectorHost
    from tests.fakes import FakeKeychain

    fake = FakeRemote("json")

    async def resolve(host, port):
        return ["93.184.216.34"]

    host = ConnectorHost(
        conn,
        home,
        FakeKeychain(),
        settings,
        user_home=tmp_path,
        use_sandbox=False,
        fetch=SafeFetch(resolver=resolve, transport=httpx.MockTransport(fake.handler)),
    )

    async def no_headers(cid):
        return {}

    host.remote_headers = no_headers
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, created_at, kind, url)"
        " VALUES ('k_0000000r', 'r', 'r', 'remote', '', '', 'work', 'authorized', 'x', 'remote', ?)",
        (URL,),
    )
    out = await host.call("k_0000000r", "search", {"q": 1})
    assert out["content"][0]["text"].startswith("ok")
    assert conn.execute("SELECT last_called_at FROM connectors WHERE id='k_0000000r'").fetchone()[0]
    await host.stop_all()
    assert fake.deleted == 1


async def test_executor_marks_unknown_when_gateway_502_after_commit(conn, home, settings, tmp_path):
    """服务端已经建好、网关回 502：账本是"结果不明"，不是"失败"。"""
    from megent.cards import CardService
    from megent.connectors.host import ConnectorHost
    from megent.connectors.store import ConnectorStore
    from megent.connectors.tools import ConnectorExecutor
    from megent.harness.actions import ActionLedger
    from megent.harness.approvals import ApprovalStore
    from megent.harness.payloads import Payloads
    from megent.outbox import Notifier
    from tests.fakes import FakeKeychain

    fake = FakeRemote("json", fail_after_commit=502)

    async def resolve(host, port):
        return ["93.184.216.34"]

    async def push(kind, data):
        pass

    host = ConnectorHost(
        conn,
        home,
        FakeKeychain(),
        settings,
        user_home=tmp_path,
        use_sandbox=False,
        fetch=SafeFetch(resolver=resolve, transport=httpx.MockTransport(fake.handler)),
    )

    async def no_headers(cid):
        return {}

    host.remote_headers = no_headers
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, created_at, kind, url)"
        " VALUES ('k_0000000r', 'r', 'r', 'remote', '', '', 'work', 'authorized', 'x', 'remote', ?)",
        (URL,),
    )
    conn.execute("INSERT INTO connector_functions VALUES ('k_0000000r', 'create', 'make', '{}', '{}', 2, 2, 1)")
    notifier = Notifier(conn, lambda: [], push)
    cards = CardService(conn, notifier, push)
    ledger = ActionLedger(conn)
    approvals = ApprovalStore(conn, settings, ledger, Payloads(home))
    ex = ConnectorExecutor(conn, ConnectorStore(conn), host, ledger, approvals, cards, notifier, approvals._payloads)
    aid = ledger.prepare_outbound(
        "t_1",
        1,
        "connector_call",
        "k_0000000r",
        {"function": "create"},
        {"connector_id": "k_0000000r", "title": "r", "function": "create", "arguments": {"title": "x"}, "tier": 2},
        1,
        "connector",
        record_id=1,
    )
    approvals._payloads.write(aid, ledger.content_of(aid))
    ledger.mark_sent(aid)
    assert await ex._execute(ledger.get(aid), 0, None) == "unknown"
    assert ledger.get(aid)["status"] == "unknown" and len(fake.calls) == 1
    await host.stop_all()
