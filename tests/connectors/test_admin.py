import json
import urllib.parse

import httpx
import pytest

from megent.cards import CardService
from megent.connectors.admin import ConnectorAdmin
from megent.connectors.install import Installer
from megent.connectors.oauth import OAuthFlows
from megent.connectors.registry import RegistryEntry
from megent.connectors.store import ConnectorStore
from megent.harness.actions import ActionLedger
from megent.harness.approvals import ApprovalStore
from megent.harness.payloads import Payloads
from megent.keychain import KnownSecrets
from megent.net.fetch import SafeFetch
from megent.outbox import Notifier
from tests.connectors.fake_oauth import FakeAuth
from tests.fakes import FakeKeychain

ENTRY = RegistryEntry(
    name="io.github/everything",
    title="everything",
    description="demo",
    version="1.0.0",
    source="npm",
    package="@modelcontextprotocol/server-everything",
    env=[],
)
FUNCS = [
    {"name": "echo", "description": "echo", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}},
    {"name": "deleteAll", "description": "delete everything", "inputSchema": {"type": "object"}},
    {"name": "buyCredits", "description": "purchase credits", "inputSchema": {"type": "object"}},
]


class Reg:
    def __init__(self, entry):
        self.entry = entry

    async def get(self, name, version=None):
        return self.entry if name == self.entry.name else None


class Host:
    def __init__(self):
        self.stopped = []

    async def list_functions(self, cid):
        return FUNCS

    async def stop(self, cid):
        self.stopped.append(cid)


@pytest.fixture
def env(conn, home, settings, tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for n in ("node", "npm", "uv"):
        (bin_dir / n).write_text("#!/bin/sh\n")
        (bin_dir / n).chmod(0o755)
    settings.set(
        "connectors.runtime",
        {"node": str(bin_dir / "node"), "npm": str(bin_dir / "npm"), "uv": str(bin_dir / "uv")},
    )

    async def run_cmd(argv, cwd, env_, timeout):
        pkg = (
            __import__("pathlib").Path(argv[argv.index("--prefix") + 1])
            / "node_modules"
            / "@modelcontextprotocol"
            / "server-everything"
        )
        pkg.mkdir(parents=True)
        (pkg / "package.json").write_text(json.dumps({"bin": {"server-everything": "dist/index.js"}}))
        return 0, "ok"

    async def push(kind, data):
        pass

    notifier = Notifier(conn, lambda: [], push)
    cards = CardService(conn, notifier, push)
    store, host, kc = ConnectorStore(conn), Host(), FakeKeychain()
    ledger = ActionLedger(conn)
    approvals = ApprovalStore(conn, settings, ledger, Payloads(home))
    installer = Installer(
        conn,
        home,
        settings,
        store,
        host,
        Reg(ENTRY),
        run_cmd=run_cmd,
        keychain=kc,
        cards=cards,
        approvals=approvals,
    )
    a = ConnectorAdmin(
        conn,
        store,
        approvals,
        cards,
        host=host,
        settings=settings,
        keychain=kc,
        known=KnownSecrets(),
        registry=Reg(ENTRY),
        installer=installer,
    )
    return a, store, cards, kc, conn, settings


async def test_user_adds_from_registry_and_confirms_tiers_without_cards(env):
    a, store, cards, kc, conn, settings = env
    row = await a.add_from_registry("io.github/everything", None, drawer="work")
    assert row["added_by"] == "user" and row["origin"] == "registry" and row["installed_by_task"] is None
    assert cards.open_cards() == []
    assert {f["name"] for f in store.functions(row["id"])} == {"echo", "deleteAll", "buyCredits"}
    with pytest.raises(ValueError):
        await a.confirm_tiers(row["id"], {"deleteAll": 1})
    await a.confirm_tiers(row["id"], {"echo": 1})
    tiers = {f["name"]: f["tier"] for f in store.functions(row["id"])}
    assert tiers["echo"] == 1 and tiers["deleteAll"] == 3
    assert store.get(row["id"])["status"] == "authorized"
    assert [e["event"] for e in a.events(row["id"])][:2] == ["tiers_confirmed", "added"]


async def test_confirm_needs_secrets_first(env):
    a, store, cards, kc, conn, settings = env
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, env, created_at)"
        " VALUES ('k_000000s1', 'x', 'x', 'npm', 'p', '1', 'work', 'installed', ?, 'x')",
        (json.dumps([{"name": "TOKEN", "required": True, "filled": False}]),),
    )
    conn.execute("INSERT INTO connector_functions VALUES ('k_000000s1', 'f', 'd', '{}', '{}', 2, NULL, 1)")
    with pytest.raises(ValueError):
        await a.confirm_tiers("k_000000s1", {"f": 2})


async def test_remove_oauth_remote_revokes_and_clears_keychain(env):
    a, store, cards, kc, conn, settings = env
    fake = FakeAuth()

    async def resolve(host, port):
        return {"mcp.example": ["93.184.216.34"], "as.example": ["93.184.216.35"]}[host]

    fetch = SafeFetch(resolver=resolve, transport=httpx.MockTransport(fake.handler))
    a._fetch = fetch
    flows = OAuthFlows(conn, store, kc, settings, KnownSecrets(), fetch, on_login=a.after_login)
    a._oauth = flows
    row = await a.add_remote("https://mcp.example/mcp", drawer="work", by="user")
    start = await a.login(row["id"])
    state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(start.url).query))["state"]
    await flows.handle_callback(state, "CODE", None)
    kc.data[f"connector:{row['id']}:client_secret"] = "cs"
    await a.remove(row["id"])
    assert not [k for k in kc.data if k.startswith(f"connector:{row['id']}:")]
    assert fake.revoked and store.get(row["id"])["status"] == "removed"
    assert [e["event"] for e in a.events(row["id"])][0] == "removed"


async def test_after_login_keeps_tiers_or_waits_for_confirm(env):
    a, store, cards, kc, conn, settings = env
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, created_at, kind, auth)"
        " VALUES ('k_000000r1', 'r', 'r', 'remote', '', '', 'work', 'authorized', 'x', 'remote', 'oauth')"
    )
    conn.execute("INSERT INTO connector_functions VALUES ('k_000000r1', 'echo', 'echo', '{}', '{}', 1, 1, 1)")
    await a.after_login("k_000000r1")
    assert store.get("k_000000r1")["status"] == "installed"
    await a.confirm_tiers("k_000000r1", {})
    await a.after_login("k_000000r1")
    assert store.get("k_000000r1")["status"] == "authorized"
