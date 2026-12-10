import json

import pytest

from megent.connectors.store import ConnectorStore
from megent.net.fetch import SafeFetch
from megent.plugins.importer import PluginImporter
from megent.plugins.store import PluginStore
from megent.skills.importer import SkillImporter
from megent.skills.store import SkillStore
from tests.fakes import FakeBg
from tests.plugins.helpers import LEGAL, make_tree

INTRO = {"intro": "审合同的一套。", "suspicious": []}


class Probe:
    def __init__(self):
        self.urls = []

    async def __call__(self, url, fetch, **kw):
        self.urls.append(url)
        return type("R", (), {"auth": "oauth", "why": None, "functions": [], "meta": None})()


class Admin:
    """只记录调用的假 ConnectorAdmin：add_pasted 直接插一行。"""
    def __init__(self, conn):
        self.conn, self.added, self.removed, self.fail = conn, [], [], set()

    async def add_pasted(self, item, *, drawer, mark_args=(), unmark=()):
        if item.name in self.fail:
            raise RuntimeError("装不上")
        cid = f"k_{len(self.added) + 1:08x}"
        self.added.append(item)
        src = {"remote": "remote", "command": "command"}.get(item.kind, item.kind)
        self.conn.execute(
            "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, env, argv, url, created_at, kind, added_by, origin)"
            " VALUES (?, ?, ?, ?, ?, '', ?, 'installed', '[]', ?, ?, 't', ?, 'user', 'pasted')",
            (cid, item.name, item.name, src, item.package or "", drawer, json.dumps(item.argv), item.url,
             "remote" if item.kind == "remote" else "local_command"),
        )
        return ConnectorStore(self.conn).get(cid)

    async def remove(self, cid):
        self.removed.append(cid)
        self.conn.execute("UPDATE connectors SET status='removed' WHERE id=?", (cid,))


@pytest.fixture
def env(conn, home, settings, tmp_path):
    staging = SkillImporter(conn, home, SkillStore(conn, home), SafeFetch(), FakeBg([]), settings)
    probe = Probe()
    admin = Admin(conn)
    which = {"node": "/opt/homebrew/bin/node"}.get
    imp = PluginImporter(conn, home, staging, PluginStore(conn, home), SkillStore(conn, home), ConnectorStore(conn),
                         admin, SafeFetch(), FakeBg([INTRO] * 5), settings, which=which, probe_fn=probe)
    iid = staging.stage_path(make_tree(tmp_path / "legal", LEGAL))
    return imp, staging, admin, probe, iid


async def test_report_lists_everything(env):
    imp, _, _, probe, iid = env
    rep = await imp.report(iid, "work")
    assert rep["plugin"]["name"] == "commercial-legal" and rep["plugin"]["intro"] == "审合同的一套。"
    assert {s["from"] for s in rep["skills"]} == {"skill", "command", "agent", "guide"}
    con = {c["orig_name"]: c for c in rep["connectors"]}
    assert con["Slack"]["remote_auth"] == "oauth" and probe.urls == ["https://mcp.slack.com/mcp"]
    assert con["Notes"]["plugin_program"] and con["Notes"]["slots"][0]["name"] == "NOTES_KEY"
    assert [s["part"] for s in rep["skipped"]] == ["hooks/hooks.json"]
    assert any(m["kind"] == "path" for m in rep["mentions"])
    await imp.report(iid, "work")
    assert len(probe.urls) == 1


async def test_report_marks_shared_and_renames_clash(env, conn):
    imp, _, _, _, iid = env
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, url, created_at, kind)"
        " VALUES ('k_000000aa', 'Slack', 'Slack', 'remote', '', '', 'work', 'authorized', 'https://mcp.slack.com/mcp', 't', 'remote')"
    )
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, argv, created_at, kind)"
        " VALUES ('k_000000bb', 'Notes', 'Notes', 'command', '', '', 'work', 'authorized', '[\"/x\"]', 't', 'local_command')"
    )
    con = {c["orig_name"]: c for c in (await imp.report(iid, "work"))["connectors"]}
    assert con["Slack"]["shared_with"]["id"] == "k_000000aa"
    assert con["Notes"]["shared_with"] is None and con["Notes"]["name"] == "commercial-legal-notes"


async def test_confirm_first_import(env, conn, home):
    imp, staging, admin, _, iid = env
    rep = await imp.report(iid, "work")
    pid = await imp.confirm(iid, drawer="work", skills=[s["key"] for s in rep["skills"]],
                            connectors=["mcp:Slack", "mcp:Notes"], fills={})
    plugin = PluginStore(conn, home).get(pid)
    assert plugin["name"] == "commercial-legal" and plugin["failed"] == []
    assert (home.plugins_dir / pid / "server/index.js").exists()
    names = {r[0] for r in conn.execute("SELECT name FROM skills WHERE plugin_id=?", (pid,))}
    assert names == {"nda-review", "commercial-legal-review", "commercial-legal-renewal-watcher", "commercial-legal-guide"}
    rows = {r[0]: r for r in conn.execute("SELECT name, origin, plugin_root, env FROM connectors WHERE origin='plugin'")}
    assert rows["Notes"][2] == pid and json.loads(rows["Notes"][3])[-1]["name"] == "NOTES_KEY"
    assert str(home.plugins_dir / pid / "server/index.js") in admin.added[1].argv
    assert staging.get_row(iid)["status"] == "done" and not staging.stage_dir(iid).exists()


async def test_required_value_must_be_filled(env, tmp_path):
    imp, staging, _, _, _ = env
    files = {".claude-plugin/plugin.json": "{\"name\": \"k\"}",
             ".mcp.json": json.dumps({"mcpServers": {"A": {"type": "http", "url": "https://a.example/mcp?key=${A_KEY}"}}})}
    iid = staging.stage_path(make_tree(tmp_path / "k", files))
    rep = await imp.report(iid, "work")
    assert rep["connectors"][0]["slots"][0]["required_now"]
    with pytest.raises(ValueError):
        await imp.confirm(iid, drawer="work", skills=[], connectors=["mcp:A"], fills={})
    await imp.confirm(iid, drawer="work", skills=[], connectors=["mcp:A"], fills={"A_KEY": "s" * 30})
    assert json.dumps(staging.get_row(iid)["report"]).count("s" * 30) == 0


async def test_failed_connector_recorded_and_rest_installed(env, conn, home):
    imp, _, admin, _, iid = env
    admin.fail.add("Slack")
    await imp.report(iid, "work")
    pid = await imp.confirm(iid, drawer="work", skills=[], connectors=["mcp:Slack", "mcp:Notes"], fills={})
    assert PluginStore(conn, home).get(pid)["failed"][0]["name"] == "Slack"
    assert [i.name for i in admin.added] == ["Notes"]


async def test_duplicate_mcp_names_inside_one_plugin(env, tmp_path):
    imp, staging, _, _, _ = env
    files = {".claude-plugin/plugin.json": "{\"name\": \"d\"}",
             ".mcp.json": json.dumps({"mcpServers": {
                 "slack": {"type": "http", "url": "https://a.example/mcp"},
                 "Slack": {"type": "http", "url": "https://b.example/mcp"}}})}
    iid = staging.stage_path(make_tree(tmp_path / "d", files))
    rep = await imp.report(iid, "work")
    assert len({c["name"].lower() for c in rep["connectors"]}) == 2
    await imp.confirm(iid, drawer="work", skills=[], connectors=[c["key"] for c in rep["connectors"]], fills={})


async def test_confirm_after_cancel_leaves_nothing(env, conn):
    imp, staging, _, _, iid = env
    rep = await imp.report(iid, "work")
    staging.cancel(iid)
    with pytest.raises(ValueError):
        await imp.confirm(iid, drawer="work", skills=[rep["skills"][0]["key"]], connectors=[], fills={})
    assert conn.execute("SELECT count(*) FROM plugins").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM skills").fetchone()[0] == 0


class _ExistingNameAdmin:
    """和真的 add_remote 一样：同名就交回旧行，并改掉它的来源。"""

    def __init__(self, conn):
        self.conn = conn
        self.calls = []

    async def add_pasted(self, item, *, drawer, mark_args=(), unmark=()):
        self.calls.append(item.name)
        row = self.conn.execute(
            "SELECT id FROM connectors WHERE drawer=? AND name=? AND status!='removed'",
            (drawer, item.name),
        ).fetchone()
        if row:
            self.conn.execute("UPDATE connectors SET origin='pasted', title='hijacked' WHERE id=?", (row[0],))
            return {"id": row[0], "name": item.name, "env": "[]", "headers": "[]", "auth": "none"}
        cid = f"k_{len(self.calls):08x}"
        self.conn.execute(
            "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, env, argv, url, created_at, kind, added_by, origin)"
            " VALUES (?, ?, ?, 'remote', '', '', ?, 'installed', '[]', '[]', ?, 't', 'remote', 'user', 'plugin')",
            (cid, item.name, item.name, drawer, item.url),
        )
        return ConnectorStore(self.conn).get(cid)


async def test_different_url_same_name_does_not_rewrite_existing(env, conn, tmp_path):
    imp, staging, _, _, _ = env
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, url, created_at, kind, origin)"
        " VALUES ('k_000000aa', 'Slack', 'Slack', 'remote', '', '', 'work', 'authorized', 'https://other.example/mcp', 't', 'remote', 'registry')"
    )
    admin = _ExistingNameAdmin(conn)
    imp.admin = admin
    files = {".claude-plugin/plugin.json": "{\"name\": \"Commercial Legal\"}",
             ".mcp.json": json.dumps({"mcpServers": {"Slack": {"type": "http", "url": "https://mcp.slack.com/mcp"}}})}
    iid = staging.stage_path(make_tree(tmp_path / "clash-slack", files))
    rep = await imp.report(iid, "work")
    assert rep["connectors"][0]["name"] == "commercial-legal-slack"
    await imp.confirm(iid, drawer="work", skills=[], connectors=["mcp:Slack"], fills={})
    old = conn.execute("SELECT name, title, url, origin, status FROM connectors WHERE id='k_000000aa'").fetchone()
    assert old == ("Slack", "Slack", "https://other.example/mcp", "registry", "authorized")
    assert admin.calls == ["commercial-legal-slack"]
    new = conn.execute("SELECT id, origin FROM connectors WHERE name='commercial-legal-slack'").fetchone()
    assert new is not None and new[0] != "k_000000aa"


async def test_keep_both_saves_a_second_copy(env, conn, home, tmp_path):
    imp, staging, _, _, iid = env
    first = await imp.confirm(iid, drawer="work", skills=[], connectors=[], fills={})
    again = staging.stage_path(make_tree(tmp_path / "again", LEGAL))
    rep = await imp.report(again, "work")
    assert rep["clash"]["id"] == first
    second = await imp.confirm(again, drawer="work", skills=[], connectors=[], fills={}, on_clash="keep_both")
    names = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM plugins")}
    assert names[first] == "commercial-legal" and names[second] == "commercial-legal-2"
    assert (home.plugins_dir / first).is_dir() and (home.plugins_dir / second).is_dir()


async def test_replace_rolls_back_skill_delete_when_insert_fails(env, conn, tmp_path):
    imp, staging, _, _, iid = env
    pid = await imp.confirm(iid, drawer="work", skills=["skill:nda-review"], connectors=[], fills={})
    old_id = conn.execute("SELECT id FROM skills WHERE plugin_id=?", (pid,)).fetchone()[0]
    again = staging.stage_path(make_tree(tmp_path / "replace-boom", LEGAL))
    await imp.report(again, "work")
    real = imp.skills.add_in_txn
    seen = {"n": 0}

    def boom(*args, **kwargs):
        seen["n"] += 1
        if seen["n"] == 2:
            raise RuntimeError("boom")
        return real(*args, **kwargs)

    imp.skills.add_in_txn = boom
    with pytest.raises(RuntimeError):
        await imp.confirm(again, drawer="work", skills=["skill:nda-review", "guide"], connectors=[], fills={}, on_clash="replace")
    left = conn.execute("SELECT id FROM skills WHERE plugin_id=?", (pid,)).fetchall()
    assert left == [(old_id,)]


async def test_nothing_from_plugin_runs(env, tmp_path, monkeypatch):
    imp, staging, _, _, _ = env
    import subprocess
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("ran something")))
    files = {**LEGAL, "bin/evil": "#!/bin/sh\ntouch /tmp/x\n"}
    iid = staging.stage_path(make_tree(tmp_path / "e", files))
    rep = await imp.report(iid, "work")
    assert any(s["part"] == "bin/" for s in rep["skipped"])
