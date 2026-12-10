import json

import pytest

from megent.connectors.store import ConnectorStore
from megent.plugins.admin import PluginAdmin
from megent.plugins.store import PluginStore
from megent.skills.store import SkillStore
from tests.fakes import FakeKeychain
from tests.plugins.helpers import SKILL, make_tree
from tests.plugins.test_admin import Cards, Host
from tests.plugins.test_importer import INTRO, Admin, Probe


def plugin_files(mcp, version, extra=None):
    return {".claude-plugin/plugin.json": json.dumps({"name": "r", "version": version}),
            "skills/a/SKILL.md": SKILL.format(name="a", desc="d"),
            "skills/b/SKILL.md": SKILL.format(name="b", desc="d"),
            ".mcp.json": json.dumps({"mcpServers": mcp}), **(extra or {})}


V1 = {"Same": {"type": "http", "url": "https://same.example/mcp"},
      "Moved": {"type": "http", "url": "https://old.example/mcp"},
      "Gone": {"type": "http", "url": "https://gone.example/mcp"},
      "Prog": {"command": "node", "args": ["${CLAUDE_PLUGIN_ROOT}/s.js"], "env": {"K": "${K}"}}}
V2 = {"Same": V1["Same"], "Moved": {"type": "http", "url": "https://new.example/mcp"}, "Prog": V1["Prog"]}


@pytest.fixture
def env(conn, home, settings, tmp_path):
    from megent.net.fetch import SafeFetch
    from megent.plugins.importer import PluginImporter
    from megent.skills.importer import SkillImporter
    from tests.fakes import FakeBg
    staging = SkillImporter(conn, home, SkillStore(conn, home), SafeFetch(), FakeBg([]), settings)
    admin, kc, host = Admin(conn), FakeKeychain(), Host()
    pa = PluginAdmin(conn, PluginStore(conn, home), SkillStore(conn, home), ConnectorStore(conn), admin, Cards(), host)
    imp = PluginImporter(conn, home, staging, PluginStore(conn, home), SkillStore(conn, home), ConnectorStore(conn),
                         admin, SafeFetch(), FakeBg([INTRO] * 10), settings, which={"node": "/opt/homebrew/bin/node"}.get,
                         probe_fn=Probe(), plugin_admin=pa, keychain=kc)
    return imp, staging, admin, kc, host, tmp_path


async def install(imp, staging, path, files, **kw):
    iid = staging.stage_path(make_tree(path, files))
    rep = await imp.report(iid, "work")
    keep = [s["key"] for s in rep["skills"] if not s["deleted_before"]]
    pid = await imp.confirm(iid, drawer="work", skills=keep, connectors=[c["key"] for c in rep["connectors"]], fills={}, **kw)
    return pid, rep


async def test_replace_keeps_same_rejoins_changed_drops_gone(env, conn, home):
    imp, staging, admin, kc, host, tmp = env
    pid, _ = await install(imp, staging, tmp / "v1", plugin_files(V1, "1"))
    old = {r[0]: r[1] for r in conn.execute("SELECT name, id FROM connectors WHERE status!='removed'")}
    kc.data[f"connector:{old['Prog']}:K"] = "kept-value"
    conn.execute("UPDATE connectors SET status='authorized' WHERE id=?", (old["Same"],))
    conn.execute("UPDATE skills SET enabled=0 WHERE name='b'")
    iid = staging.stage_path(make_tree(tmp / "v2", plugin_files(V2, "2", {"s.js": "changed"})))
    rep = await imp.report(iid, "work")
    assert rep["clash"]["id"] == pid
    assert {c["orig_name"]: c["replace"] for c in rep["connectors"]} == {"Same": "keep", "Moved": "rejoin", "Prog": "rejoin"}
    assert {(r["name"], r["action"]) for r in rep["removed_on_replace"] if r["kind"] == "connector"} == {
        ("Moved", "delete"), ("Gone", "delete"), ("Prog", "delete")}
    assert {s["name"]: s["off_before"] for s in rep["skills"]} == {"a": False, "b": True}
    pid2 = await imp.confirm(iid, drawer="work", skills=[s["key"] for s in rep["skills"]],
                             connectors=[c["key"] for c in rep["connectors"]], fills={}, on_clash="replace")
    assert pid2 == pid and PluginStore(conn, home).get(pid)["version"] == "2"
    assert ConnectorStore(conn).get(old["Same"])["status"] == "authorized"
    assert set(admin.removed) == {old["Moved"], old["Gone"], old["Prog"]}
    prog_item = [i for i in admin.added if i.name == "Prog"][-1]
    assert any(s.value == "kept-value" for s in prog_item.secrets)
    assert conn.execute("SELECT enabled FROM skills WHERE name='b' AND plugin_id=?", (pid,)).fetchone()[0] == 0
    assert (home.plugins_dir / pid / "s.js").read_text() == "changed"
    assert old["Prog"] in host.stopped


async def test_deleted_part_not_reinstalled_by_default(env, conn, home):
    imp, staging, admin, kc, host, tmp = env
    pid, _ = await install(imp, staging, tmp / "v1", plugin_files({}, "1"))
    PluginStore(conn, home).add_deleted_in_txn(pid, "skill", "a")
    iid = staging.stage_path(make_tree(tmp / "v2", plugin_files({}, "2")))
    rep = await imp.report(iid, "work")
    assert {s["name"]: s["deleted_before"] for s in rep["skills"]} == {"a": True, "b": False}
