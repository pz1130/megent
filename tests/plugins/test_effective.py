from megent.connectors.store import ConnectorStore
from megent.skills.store import SkillStore


def add_plugin(conn, pid, enabled=1, drawer="work"):
    conn.execute(
        "INSERT INTO plugins (id, name, drawer, source, enabled, tree_sha256, imported_at, updated_at)"
        " VALUES (?, ?, ?, 'file', ?, 'x', 't', 't')",
        (pid, pid, drawer, enabled),
    )


def add_skill(conn, sid, name, plugin_id=None, enabled=1):
    cur = conn.execute(
        "INSERT INTO skills (id, name, description, origin, drawer, enabled, from_others, has_scripts, tree_sha256, body, created_at, plugin_id)"
        " VALUES (?, ?, 'd', 'plugin', 'work', ?, 1, 0, 'x', '', 't', ?)",
        (sid, name, enabled, plugin_id),
    )
    conn.execute("INSERT INTO skill_fts(rowid, name, description, body) VALUES (?, ?, 'd', '')", (cur.lastrowid, name))


def add_conn(conn, cid, enabled=1):
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, created_at, enabled)"
        " VALUES (?, ?, ?, 'remote', '', '', 'work', 'authorized', 't', ?)",
        (cid, cid, cid, enabled),
    )


def link(conn, pid, cid, created):
    conn.execute(
        "INSERT INTO plugin_connectors (plugin_id, connector_id, orig_name, created_by_plugin, config_key)"
        " VALUES (?, ?, ?, ?, 'ck')",
        (pid, cid, cid, created),
    )


def test_skill_effective_follows_plugin(conn, home):
    store = SkillStore(conn, home)
    add_plugin(conn, "p_00000001", enabled=0)
    add_skill(conn, "s_00000001", "legal-review", "p_00000001")
    add_skill(conn, "s_00000002", "mine")
    row = store.get("s_00000001")
    assert not row["enabled"] and row["own_enabled"] and row["plugin_id"] == "p_00000001"
    assert [s["id"] for s in store.enabled("work")] == ["s_00000002"]
    assert store.find("work", "", 1)[1] == 1
    conn.execute("UPDATE plugins SET enabled=1")
    assert store.get("s_00000001")["enabled"]


def test_connector_off_only_when_all_linked_plugins_off(conn):
    store = ConnectorStore(conn)
    add_plugin(conn, "p_00000001", enabled=0)
    add_plugin(conn, "p_00000002", enabled=1)
    add_conn(conn, "k_00000001")
    link(conn, "p_00000001", "k_00000001", 1)
    link(conn, "p_00000002", "k_00000001", 0)
    assert store.get("k_00000001")["enabled"]
    conn.execute("UPDATE plugins SET enabled=0")
    assert not store.get("k_00000001")["enabled"] and store.get("k_00000001")["own_enabled"]
    assert store.live("work") == []


def test_jc_own_connector_shared_by_plugin_stays_on(conn):
    store = ConnectorStore(conn)
    add_plugin(conn, "p_00000001", enabled=0)
    add_conn(conn, "k_00000002")
    link(conn, "p_00000001", "k_00000002", 0)
    assert store.get("k_00000002")["enabled"]
    assert [c["id"] for c in store.live("work")] == ["k_00000002"]


def test_own_switch_off_wins(conn):
    store = ConnectorStore(conn)
    add_plugin(conn, "p_00000001", enabled=1)
    add_conn(conn, "k_00000003", enabled=0)
    link(conn, "p_00000001", "k_00000003", 1)
    assert not store.get("k_00000003")["enabled"]
