# tests/net/test_fetch.py
import asyncio

import httpcore
import httpx
import pytest

from megent.net.fetch import Cred, FetchRefused, Policy, SafeFetch, is_public_ip


def resolver_of(table):
    calls = []

    async def resolve(host, port):
        calls.append(host)
        val = table[host]
        return val.pop(0) if isinstance(val, list) and val and isinstance(val[0], list) else val

    resolve.calls = calls
    return resolve


def fetch_with(handler, table):
    return SafeFetch(resolver=resolver_of(table), transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("ip,ok", [
    ("93.184.216.34", True), ("2606:4700::1111", True),
    ("127.0.0.1", False), ("10.1.2.3", False), ("172.16.0.1", False), ("192.168.1.1", False),
    ("169.254.169.254", False), ("100.64.0.1", False), ("0.0.0.0", False), ("224.0.0.1", False),
    ("::1", False), ("fe80::1", False), ("fc00::1", False), ("::ffff:10.0.0.1", False), ("::ffff:93.184.216.34", True),
])
def test_is_public_ip(ip, ok):
    assert is_public_ip(ip) is ok


class FakeStream(httpcore.AsyncNetworkStream):
    """假网络流：记下 TLS 握手用的主机名，回一个固定的 200。"""

    def __init__(self, log):
        self.log, self.sent = log, False

    async def write(self, buffer, timeout=None):
        self.sent = True

    async def read(self, max_bytes, timeout=None):
        if self.sent:
            self.sent = False
            return b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
        return b""

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self.log.append(("tls", server_hostname))
        return self

    async def aclose(self):
        pass

    def get_extra_info(self, info):
        return None


class FakeBackend(httpcore.AsyncNetworkBackend):
    def __init__(self):
        self.log = []

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.log.append(("tcp", host, port))
        return FakeStream(self.log)

    async def sleep(self, seconds):
        pass


async def test_connects_to_pinned_ip_with_hostname_for_tls():
    backend = FakeBackend()

    async def resolve(host, port):
        return ["93.184.216.34"]

    f = SafeFetch(resolver=resolve, backend=backend)
    r = await f.request("GET", "https://api.example.com/x", policy=Policy(Cred.NONE))
    assert r.status == 200 and r.body == b"ok" and r.url == "https://api.example.com/x"
    assert backend.log == [("tcp", "93.184.216.34", 443), ("tls", "api.example.com")]


async def test_two_hosts_on_same_ip_never_share_a_tls_connection():
    backend = FakeBackend()

    async def resolve(host, port):
        return ["93.184.216.34"]

    f = SafeFetch(resolver=resolve, backend=backend)
    await f.request("GET", "https://a.example/", policy=Policy(Cred.NONE))
    await f.request("GET", "https://b.example/", policy=Policy(Cred.NONE))
    assert [x for x in backend.log if x[0] == "tls"] == [("tls", "a.example"), ("tls", "b.example")]
    assert [x for x in backend.log if x[0] == "tcp"] == [("tcp", "93.184.216.34", 443)] * 2


async def test_dns_rebinding_uses_first_resolution_only():
    backend = FakeBackend()
    answers = [["93.184.216.34"], ["10.0.0.5"]]

    async def resolve(host, port):
        return answers.pop(0)

    f = SafeFetch(resolver=resolve, backend=backend)
    await f.request("GET", "https://rebind.example/a", policy=Policy(Cred.NONE))
    assert ("tcp", "93.184.216.34", 443) in backend.log and answers == [["10.0.0.5"]]


async def test_unpinned_host_cannot_connect():
    from megent.net.fetch import PinnedBackend, PinnedTransport
    b = PinnedBackend(FakeBackend())
    with pytest.raises(httpcore.ConnectError):
        await b.connect_tcp("never-checked.example", 443)
    assert hasattr(PinnedTransport(b), "_pool")


async def test_any_private_address_refused_before_request():
    hits = []
    f = fetch_with(lambda req: hits.append(1) or httpx.Response(200), {"evil.example": ["93.184.216.34", "127.0.0.1"]})
    with pytest.raises(FetchRefused) as e:
        await f.request("GET", "https://evil.example/", policy=Policy(Cred.NONE))
    assert e.value.reason == "address" and hits == []


@pytest.mark.parametrize("url", ["https://127.0.0.1/x", "https://169.254.169.254/latest/meta-data", "https://[::1]/"])
async def test_literal_internal_addresses_refused(url):
    f = fetch_with(lambda req: httpx.Response(200), {})
    with pytest.raises(FetchRefused) as e:
        await f.request("GET", url, policy=Policy(Cred.NONE))
    assert e.value.reason == "address"


async def test_http_refused_except_jc_local():
    f = fetch_with(lambda req: httpx.Response(200, content=b"l"), {"localhost": ["127.0.0.1"]})
    with pytest.raises(FetchRefused) as e:
        await f.request("GET", "http://example.com/", policy=Policy(Cred.NONE))
    assert e.value.reason == "scheme"
    with pytest.raises(FetchRefused):
        await f.request("GET", "http://localhost:9000/", policy=Policy(Cred.NONE, allow_local=("localhost", 9001)))
    r = await f.request("GET", "http://localhost:9000/", policy=Policy(Cred.NONE, allow_local=("localhost", 9000)))
    assert r.body == b"l"


async def test_local_exception_does_not_extend_to_redirect_target():
    def handler(req):
        if req.url.port == 9000:
            return httpx.Response(302, headers={"location": "http://127.0.0.1:9100/meta"})
        return httpx.Response(200)

    f = fetch_with(handler, {"localhost": ["127.0.0.1"]})
    with pytest.raises(FetchRefused) as e:
        await f.request("GET", "http://localhost:9000/", policy=Policy(Cred.NONE, allow_local=("localhost", 9000)))
    assert e.value.reason in ("scheme", "address")


async def test_secret_requests_never_follow_redirects():
    hits = []

    def handler(req):
        hits.append(str(req.url))
        return httpx.Response(307, headers={"location": "https://other.example/token"})

    f = fetch_with(handler, {"as.example": ["93.184.216.34"], "other.example": ["93.184.216.35"]})
    with pytest.raises(FetchRefused) as e:
        await f.request("POST", "https://as.example/token", policy=Policy(Cred.SECRET), data={"code": "abc"})
    assert e.value.reason == "redirect" and len(hits) == 1


async def test_resource_token_stays_on_same_origin():
    def handler(req):
        if req.url.path == "/mcp":
            return httpx.Response(307, headers={"location": "https://mcp.example/mcp2"})
        if req.url.path == "/mcp2":
            return httpx.Response(307, headers={"location": "https://cdn.example/x"})
        return httpx.Response(200)

    f = fetch_with(handler, {"mcp.example": ["93.184.216.34"], "cdn.example": ["93.184.216.36"]})
    with pytest.raises(FetchRefused) as e:
        await f.request(
            "POST", "https://mcp.example/mcp", policy=Policy(Cred.RESOURCE),
            headers={"authorization": "Bearer T"}, json_body={},
        )
    assert e.value.reason == "redirect"


async def test_unauthenticated_redirect_rechecked_each_hop():
    def handler(req):
        return httpx.Response(302, headers={"location": "https://inner.example/meta"})

    f = fetch_with(handler, {"pub.example": ["93.184.216.34"], "inner.example": ["192.168.0.2"]})
    with pytest.raises(FetchRefused) as e:
        await f.request("GET", "https://pub.example/.well-known/x", policy=Policy(Cred.NONE))
    assert e.value.reason == "address"


async def test_redirect_limit():
    f = fetch_with(
        lambda req: httpx.Response(302, headers={"location": "https://pub.example/n"}),
        {"pub.example": ["93.184.216.34"]},
    )
    with pytest.raises(FetchRefused) as e:
        await f.request("GET", "https://pub.example/", policy=Policy(Cred.NONE, max_redirects=3))
    assert e.value.reason == "redirect"


async def test_too_big_stops_while_reading(tmp_path):
    async def body():
        for _ in range(20):
            yield b"x" * 100_000

    f = fetch_with(lambda req: httpx.Response(200, content=body()), {"pub.example": ["93.184.216.34"]})
    with pytest.raises(FetchRefused) as e:
        await f.request("GET", "https://pub.example/", policy=Policy(Cred.NONE, max_bytes=1_000_000))
    assert e.value.reason == "too_big"
    with pytest.raises(FetchRefused):
        await f.download("https://pub.example/", tmp_path / "a.zip", policy=Policy(Cred.NONE, max_bytes=1_000_000))
    assert not (tmp_path / "a.zip").exists()


async def test_total_timeout():
    async def handler(req):
        await asyncio.sleep(1)
        return httpx.Response(200)

    f = fetch_with(handler, {"pub.example": ["93.184.216.34"]})
    with pytest.raises(FetchRefused) as e:
        await f.request("GET", "https://pub.example/", policy=Policy(Cred.NONE, total_timeout_s=0.1))
    assert e.value.reason == "timeout"


async def test_no_cookies_sent_back():
    seen = []

    def handler(req):
        seen.append(req.headers.get("cookie"))
        return httpx.Response(200, headers={"set-cookie": "sid=1"})

    f = fetch_with(handler, {"pub.example": ["93.184.216.34"]})
    await f.request("GET", "https://pub.example/", policy=Policy(Cred.NONE))
    await f.request("GET", "https://pub.example/", policy=Policy(Cred.NONE))
    assert seen == [None, None]
