import httpx
import pytest

from megent.cards import CardService
from megent.connectors.admin import ConnectorAdmin
from megent.connectors.probe import probe
from megent.connectors.registry import Registry, RegistryEntry, _parse_entry
from megent.connectors.store import ConnectorStore
from megent.keychain import KnownSecrets
from megent.net.fetch import SafeFetch
from megent.outbox import Notifier
from tests.connectors.fake_oauth import FakeAuth
from tests.connectors.fake_remote import FakeRemote
from tests.fakes import FakeKeychain

IPS = {
    "mcp.example": "93.184.216.34",
    "as.example": "93.184.216.35",
    "open.example": "93.184.216.40",
    "localhost": "127.0.0.1",
}


def fetch(handler):
    async def resolve(host, port):
        return [IPS[host]]

    return SafeFetch(resolver=resolve, transport=httpx.MockTransport(handler))


def test_registry_keeps_remote_only_entries():
    item = {
        "server": {
            "name": "com.notion/mcp",
            "description": "Notion",
            "version": "1.0.0",
            "remotes": [{"type": "streamable-http", "url": "https://mcp.notion.com/mcp"}],
        }
    }
    e = _parse_entry(item)
    assert e.source == "remote" and e.remote_url == "https://mcp.notion.com/mcp" and e.package == ""
    assert _parse_entry({"server": {"name": "x", "remotes": [{"type": "streamable-http", "url": "http://x"}]}}) is None


async def test_probe_three_ways():
    open_srv = FakeRemote("json")
    assert (await probe("https://open.example/mcp", fetch(open_srv.handler))).auth == "none"
    r = await probe("https://mcp.example/mcp", fetch(FakeAuth().handler))
    assert r.auth == "oauth" and r.meta.issuer == "https://as.example"

    async def bare_401(req):
        return httpx.Response(401)

    assert (await probe("https://mcp.example/mcp", fetch(bare_401))).auth == "token"
    assert (
        await probe(
            "https://mcp.example/mcp",
            fetch(open_srv.handler),
            registry_headers=[{"name": "X-Key", "required": True}],
        )
    ).auth == "token"


async def test_probe_error_on_internal_address():
    r = await probe("https://127.0.0.1/mcp", fetch(FakeRemote().handler))
    assert r.auth == "error" and r.why


@pytest.fixture
def admin(conn, settings):
    async def push(kind, data):
        pass

    notifier = Notifier(conn, lambda: [], push)
    cards = CardService(conn, notifier, push)

    def make(handler):
        return ConnectorAdmin(
            conn,
            ConnectorStore(conn),
            None,
            cards,
            settings=settings,
            fetch=fetch(handler),
            keychain=FakeKeychain(),
            known=KnownSecrets(),
        )

    return make


async def test_user_adds_open_remote_awaits_tiers(admin, conn):
    a = admin(FakeRemote("json").handler)
    row = await a.add_remote("https://open.example/mcp", drawer="work", by="user")
    assert (row["status"], row["auth"], row["origin"], row["added_by"], row["kind"]) == (
        "installed",
        "none",
        "url",
        "user",
        "remote",
    )
    assert {f["name"] for f in ConnectorStore(conn).functions(row["id"])} == {"search", "create"}


async def test_user_adds_oauth_remote_awaits_login(admin):
    row = await admin(FakeAuth().handler).add_remote("https://mcp.example/mcp", drawer="work", by="user")
    assert row["status"] == "awaiting_login" and row["auth"] == "oauth" and row["oauth_meta"]


async def test_agent_gets_no_local_exception_jc_does(admin):
    a = admin(FakeRemote("json").handler)
    with pytest.raises(ValueError):
        await a.add_remote("http://localhost:9000/mcp", drawer="work", by="agent")
    row = await a.add_remote("http://localhost:9000/mcp", drawer="work", by="user")
    assert row["local_ok"] == 1 and row["status"] == "installed"


async def test_token_remote_set_header_then_lists(admin, conn):
    srv = FakeRemote("json", token="T0")

    async def handler(req):
        return await srv.handler(req)

    a = admin(handler)
    row = await a.add_remote("https://open.example/mcp", drawer="work", by="user")
    assert row["auth"] == "token" and row["status"] == "installed"
    await a.set_header(row["id"], "Authorization", "T0")
    assert {f["name"] for f in ConnectorStore(conn).functions(row["id"])} == {"search", "create"}
    assert a._keychain.data[f"connector:{row['id']}:Authorization"] == "T0"


async def test_unreachable_is_error_and_reprobe(admin, conn):
    state = {"up": False}
    srv = FakeRemote("json")

    async def handler(req):
        if not state["up"]:
            raise httpx.ConnectError("down")
        return await srv.handler(req)

    a = admin(handler)
    row = await a.add_remote("https://open.example/mcp", drawer="work", by="user")
    assert row["status"] == "error" and row["last_error"]
    state["up"] = True
    row = await a.reprobe(row["id"])
    assert row["status"] == "installed" and row["auth"] == "none"


async def test_agent_install_remote_entry_sends_notice_with_next_step(conn, settings, tasks, history, admin):
    from megent.connectors.tools import ConnectorTools
    from megent.drawers import Drawer
    from megent.harness.plan import PlanStore
    from megent.tasks.store import TaskState as S

    entry = RegistryEntry(
        name="com.notion/mcp",
        title="mcp",
        description="",
        version="1.0.0",
        source="remote",
        package="",
        env=[],
        remote_url="https://mcp.example/mcp",
        remote_type="streamable-http",
    )

    class Reg:
        async def get(self, name, version=None):
            return entry

    plans = PlanStore(conn)
    t = tasks.create(history.new_session("x"), "Notion", "client", drawer=Drawer.WORK, prompt_version="stage3-1")
    tasks.transition(t.id, S.RUNNING, "s")
    plans.save(t.id, [{"text": "查 Notion", "done": False}])
    a = admin(FakeAuth().handler)
    tools = ConnectorTools(conn, tasks, plans, ConnectorStore(conn), None, Reg(), None, admin=a)
    tools.cards = a._cards
    out = await tools.install(
        tasks.issue_lease(t.id),
        tasks.config(t.id),
        {"name": "com.notion/mcp", "reason": "查 Notion", "plan_step": 1},
        1,
    )
    assert "远程" in out.text and "登录" in out.text
    row = conn.execute("SELECT added_by, installed_by_task, status FROM connectors").fetchone()
    assert row == ("agent", t.id, "awaiting_login")
    card = a._cards.open_cards()[0]
    assert "请在客户端的「技能和连接器」里点登录" in a._cards.client_view(card.id)["prompt"]
