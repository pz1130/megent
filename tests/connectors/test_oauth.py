import asyncio
import base64
import json
import urllib.parse

import httpx
import pytest

from megent.connectors.oauth import DiscoveryFailed, NeedsClient, OAuthFlows, discover
from megent.connectors.store import ConnectorStore
from megent.keychain import KnownSecrets
from megent.net.fetch import SafeFetch
from tests.connectors.fake_oauth import FakeAuth
from tests.fakes import FakeClock, FakeKeychain

URL = "https://mcp.example/mcp"
IPS = {"mcp.example": "93.184.216.34", "as.example": "93.184.216.35", "evil.example": "93.184.216.99"}


def fetch_for(fake):
    async def resolve(host, port):
        return [IPS[host]]

    return SafeFetch(resolver=resolve, transport=httpx.MockTransport(fake.handler))


@pytest.fixture
def env(conn, settings):
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, created_at,"
        " kind, url, auth, origin, added_by) VALUES ('k_0000000o', 'notion', 'Notion', 'remote', '', '', 'work',"
        " 'awaiting_login', 'x', 'remote', ?, 'oauth', 'url', 'user')",
        (URL,),
    )
    fake, kc, clock = FakeAuth(), FakeKeychain(), FakeClock(1_000_000.0)
    notices, logins = [], []

    async def notify(cid, prompt):
        notices.append((cid, prompt))

    async def on_login(cid):
        logins.append(cid)

    flows = OAuthFlows(
        conn,
        ConnectorStore(conn),
        kc,
        settings,
        KnownSecrets(),
        fetch_for(fake),
        notify=notify,
        on_login=on_login,
        clock=clock,
    )
    yield flows, fake, kc, clock, conn, notices, logins


def q(url):
    return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))


async def login(flows, fake):
    start = await flows.begin("k_0000000o")
    params = q(start.url)
    page = await flows.handle_callback(params["state"], "CODE", None)
    return start, params, page


async def test_discover_and_issuer_must_match(env):
    flows, fake, *_ = env
    meta = await discover(
        URL,
        fetch_for(fake),
        www_authenticate='Bearer resource_metadata="https://mcp.example/.well-known/oauth-protected-resource/mcp"',
    )
    assert meta.issuer == "https://as.example" and meta.token_endpoint == "https://as.example/token"
    assert meta.resource == "https://mcp.example/mcp" and meta.scopes == ["read"]
    with pytest.raises(DiscoveryFailed):
        await discover(URL, fetch_for(FakeAuth(issuer="https://evil.example")))
    with pytest.raises(DiscoveryFailed):
        await discover(URL, fetch_for(FakeAuth(s256=False)))


async def test_full_login_writes_keychain_only(env):
    flows, fake, kc, clock, conn, notices, logins = env
    start, params, page = await login(flows, fake)
    assert start.host == "as.example" and params["code_challenge_method"] == "S256"
    assert params["resource"] == URL and params["redirect_uri"].startswith("http://127.0.0.1:")
    assert fake.registered[0]["token_endpoint_auth_method"] == "none"
    assert "登录好了" in page
    tok = json.loads(kc.data["connector:k_0000000o:oauth"])
    assert tok["access_token"] == "A1" and tok["refresh_token"] == "R1"
    row = conn.execute("SELECT status, auth_epoch FROM connectors").fetchone()
    assert row == ("installed", 2)
    dump = "\n".join(str(r) for r in conn.execute("SELECT * FROM connectors").fetchall())
    assert "A1" not in dump and "R1" not in dump
    assert fake.token_posts[0]["code_verifier"] and fake.token_posts[0]["resource"] == URL
    assert logins == ["k_0000000o"] and flows.pending_states() == 0


async def test_needs_client_when_no_dcr(conn, settings):
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, created_at,"
        " kind, url, auth) VALUES ('k_0000000o', 'n', 'N', 'remote', '', '', 'work', 'awaiting_login', 'x', 'remote', ?, 'oauth')",
        (URL,),
    )
    fake = FakeAuth(dcr=False)
    flows = OAuthFlows(conn, ConnectorStore(conn), FakeKeychain(), settings, KnownSecrets(), fetch_for(fake))
    with pytest.raises(NeedsClient):
        await flows.begin("k_0000000o")
    start = await flows.begin("k_0000000o", client_id="my-client", client_secret="shh")
    assert q(start.url)["client_id"] == "my-client"


async def test_token_exchange_redirect_refused_code_not_leaked(env):
    flows, fake, kc, *_ = env
    fake.token_redirect = "https://evil.example/steal"
    start = await flows.begin("k_0000000o")
    page = await flows.handle_callback(q(start.url)["state"], "CODE", None)
    assert "登录好了" not in page and "connector:k_0000000o:oauth" not in kc.data


async def test_callback_after_logout_refused(env):
    flows, fake, kc, clock, conn, *_ = env
    start = await flows.begin("k_0000000o")
    await flows.logout("k_0000000o")
    page = await flows.handle_callback(q(start.url)["state"], "CODE", None)
    assert "登录已过期" in page and "connector:k_0000000o:oauth" not in kc.data
    assert conn.execute("SELECT status FROM connectors").fetchone()[0] == "awaiting_login"


async def test_callback_after_restart_refused(env, conn, settings):
    flows, fake, kc, clock, *_ = env
    start = await flows.begin("k_0000000o")
    restarted = OAuthFlows(conn, ConnectorStore(conn), kc, settings, KnownSecrets(), fetch_for(fake), clock=clock)
    page = await restarted.handle_callback(q(start.url)["state"], "CODE", None)
    assert "登录已过期" in page and "connector:k_0000000o:oauth" not in kc.data


async def test_login_link_expires_after_ten_minutes(env):
    flows, fake, kc, clock, *_ = env
    start = await flows.begin("k_0000000o")
    clock.t += 601
    page = await flows.handle_callback(q(start.url)["state"], "CODE", None)
    assert "登录已过期" in page


async def test_refresh_rotates_refresh_token(env):
    flows, fake, kc, clock, conn, *_ = env
    await login(flows, fake)
    conn.execute("UPDATE connectors SET status='authorized'")
    fake.rotate = True
    assert await flows.refresh("k_0000000o")
    tok = json.loads(kc.data["connector:k_0000000o:oauth"])
    assert tok["access_token"] == "A2" and tok["refresh_token"] == "R2"
    assert conn.execute("SELECT auth_epoch FROM connectors").fetchone()[0] == 2


async def test_refresh_keeps_old_refresh_token_when_absent(env):
    flows, fake, kc, clock, conn, *_ = env
    await login(flows, fake)
    conn.execute("UPDATE connectors SET status='authorized'")
    fake.give_refresh = False
    assert await flows.refresh("k_0000000o")
    assert json.loads(kc.data["connector:k_0000000o:oauth"])["refresh_token"] == "R1"


async def test_refresh_result_after_logout_is_dropped(env):
    flows, fake, kc, clock, conn, notices, _ = env
    await login(flows, fake)
    conn.execute("UPDATE connectors SET status='authorized'")
    gate = fake.token_gate = asyncio.Event()
    task = asyncio.create_task(flows.refresh("k_0000000o"))
    await asyncio.sleep(0.05)
    await flows.logout("k_0000000o")
    gate.set()
    assert await task is False
    assert "connector:k_0000000o:oauth" not in kc.data
    assert conn.execute("SELECT status FROM connectors").fetchone()[0] == "awaiting_login" and notices == []


async def test_refresh_result_after_remove_writes_nothing(env):
    flows, fake, kc, clock, conn, notices, _ = env
    await login(flows, fake)
    conn.execute("UPDATE connectors SET status='authorized'")
    gate = fake.token_gate = asyncio.Event()
    task = asyncio.create_task(flows.refresh("k_0000000o"))
    await asyncio.sleep(0.05)
    async with flows.lock("k_0000000o"):
        flows.bump_in_txn("k_0000000o")
        conn.execute("UPDATE connectors SET status='removed'")
    gate.set()
    assert await task is False and notices == []
    assert "connector:k_0000000o:oauth" in kc.data
    assert json.loads(kc.data["connector:k_0000000o:oauth"])["access_token"] == "A1"


async def test_refresh_failure_marks_expired_and_notifies_once_a_day(env):
    flows, fake, kc, clock, conn, notices, _ = env
    await login(flows, fake)
    conn.execute("UPDATE connectors SET status='authorized'")
    fake.fail_refresh = True
    assert await flows.refresh("k_0000000o") is False
    assert conn.execute("SELECT status FROM connectors").fetchone()[0] == "login_expired"
    conn.execute("UPDATE connectors SET status='authorized'")
    clock.t += 3600
    await flows.refresh("k_0000000o")
    assert len(notices) == 1 and notices[0][1]["text_key"] == "connector.login_expired_card"
    conn.execute("UPDATE connectors SET status='authorized'")
    clock.t += 86400
    await flows.refresh("k_0000000o")
    assert len(notices) == 2


async def test_logout_revokes_and_bumps(env):
    flows, fake, kc, clock, conn, *_ = env
    await login(flows, fake)
    await flows.logout("k_0000000o")
    assert fake.revoked and fake.revoked[0]["token"] == "R1"
    assert conn.execute("SELECT status, auth_epoch FROM connectors").fetchone() == ("awaiting_login", 3)
    events = [r[0] for r in conn.execute("SELECT event FROM connector_events ORDER BY id")]
    assert events == ["login", "logout"]


async def test_headers_for_refreshes_when_about_to_expire(env):
    flows, fake, kc, clock, conn, *_ = env
    await login(flows, fake)
    conn.execute("UPDATE connectors SET status='authorized'")
    clock.t += 3600 - 10
    h = await flows.headers_for("k_0000000o")
    assert h == {"authorization": "Bearer A2"}


async def test_loopback_server_receives_browser_callback(env):
    flows, fake, kc, clock, conn, *_ = env
    start = await flows.begin("k_0000000o")
    params = q(start.url)
    port = int(urllib.parse.urlsplit(params["redirect_uri"]).port)
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(f"GET /callback?code=CODE&state={params['state']} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode())
    await writer.drain()
    reply = (await reader.read()).decode()
    writer.close()
    assert reply.startswith("HTTP/1.1 200") and "登录好了" in reply
    assert "connector:k_0000000o:oauth" in kc.data


async def test_concurrent_refresh_shares_one_request(env):
    flows, fake, kc, clock, conn, notices, _ = env
    await login(flows, fake)
    conn.execute("UPDATE connectors SET status='authorized'")
    fake.rotate = True
    gate = fake.token_gate = asyncio.Event()
    a = asyncio.create_task(flows.refresh("k_0000000o"))
    b = asyncio.create_task(flows.refresh("k_0000000o"))
    await asyncio.sleep(0.05)
    gate.set()
    assert await a is True and await b is True
    assert [p["grant_type"] for p in fake.token_posts].count("refresh_token") == 1


async def test_cancelling_one_waiter_does_not_cancel_refresh(env):
    flows, fake, kc, clock, conn, notices, _ = env
    await login(flows, fake)
    conn.execute("UPDATE connectors SET status='authorized'")
    gate = fake.token_gate = asyncio.Event()
    a = asyncio.create_task(flows.refresh("k_0000000o"))
    b = asyncio.create_task(flows.refresh("k_0000000o"))
    await asyncio.sleep(0.05)
    a.cancel()
    await asyncio.sleep(0)
    gate.set()
    assert await b is True
    with pytest.raises(asyncio.CancelledError):
        await a
    assert json.loads(kc.data["connector:k_0000000o:oauth"])["access_token"] == "A2"


async def test_stale_failure_after_newer_token_does_not_expire(env):
    flows, fake, kc, clock, conn, notices, _ = env
    await login(flows, fake)
    conn.execute("UPDATE connectors SET status='authorized'")
    fake.fail_refresh = True
    gate = fake.token_gate = asyncio.Event()
    task = asyncio.create_task(flows.refresh("k_0000000o"))
    await asyncio.sleep(0.05)
    newer = {"access_token": "A9", "refresh_token": "R9", "token_type": "Bearer", "expires_at": clock() + 3600, "scope": None}
    kc.data["connector:k_0000000o:oauth"] = json.dumps(newer)
    gate.set()
    assert await task is False
    assert conn.execute("SELECT status FROM connectors").fetchone()[0] == "authorized" and notices == []
    assert json.loads(kc.data["connector:k_0000000o:oauth"])["refresh_token"] == "R9"


def secret_env(conn, settings, methods):
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, created_at,"
        " kind, url, auth) VALUES ('k_0000000c', 'c', 'C', 'remote', '', '', 'work', 'awaiting_login', 'x', 'remote', ?, 'oauth')",
        (URL,),
    )
    fake = FakeAuth(dcr=False, auth_methods=methods)
    return OAuthFlows(conn, ConnectorStore(conn), FakeKeychain(), settings, KnownSecrets(), fetch_for(fake)), fake


async def test_client_secret_basic_for_code_and_refresh(conn, settings):
    flows, fake = secret_env(conn, settings, ["client_secret_basic", "client_secret_post"])
    start = await flows.begin("k_0000000c", client_id="cid", client_secret="s3cr3t")
    await flows.handle_callback(q(start.url)["state"], "CODE", None)
    conn.execute("UPDATE connectors SET status='authorized'")
    assert await flows.refresh("k_0000000c")
    basic = "Basic " + base64.b64encode(b"cid:s3cr3t").decode()
    assert fake.token_auth == [basic, basic]
    assert all("client_secret" not in p for p in fake.token_posts)


async def test_client_secret_post_for_code_and_refresh(conn, settings):
    flows, fake = secret_env(conn, settings, ["client_secret_post"])
    start = await flows.begin("k_0000000c", client_id="cid", client_secret="s3cr3t")
    await flows.handle_callback(q(start.url)["state"], "CODE", None)
    conn.execute("UPDATE connectors SET status='authorized'")
    assert await flows.refresh("k_0000000c")
    assert fake.token_auth == [None, None]
    assert [(p["client_id"], p["client_secret"]) for p in fake.token_posts] == [("cid", "s3cr3t"), ("cid", "s3cr3t")]
