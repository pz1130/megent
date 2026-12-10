import pytest

from megent.connectors.store import ConnectorStore
from megent.db import transaction
from megent.plugins.admin import PluginAdmin
from megent.plugins.store import PluginStore
from megent.skills.store import SkillStore
from tests.plugins.test_effective import add_conn, add_plugin, add_skill, link


class FakeConnAdmin:
    def __init__(self, conn):
        self.conn, self.removed, self.voided = conn, [], []

    def void_for_off_in_txn(self, cid):
        self.voided.append(cid)
        return [f"c_{cid}"]

    async def remove(self, cid):
        self.removed.append(cid)
        self.conn.execute("UPDATE connectors SET status='removed' WHERE id=?", (cid,))


class Cards:
    def __init__(self):
        self.voided, self.pushed = [], 0

    async def announce_void(self, cids):
        self.voided.extend(cids)

    async def push(self, kind, data):
        self.pushed += 1


class Host:
    def __init__(self):
        self.stopped = []

    async def stop(self, cid):
        self.stopped.append(cid)


@pytest.fixture
def pa(conn, home):
    ca, cards, host = FakeConnAdmin(conn), Cards(), Host()
    a = PluginAdmin(conn, PluginStore(conn, home), SkillStore(conn, home), ConnectorStore(conn), ca, cards, host)
    add_plugin(conn, "p_00000001")
    add_plugin(conn, "p_00000002")
    add_conn(conn, "k_00000001")
    add_conn(conn, "k_00000002")
    add_conn(conn, "k_00000003")
    link(conn, "p_00000001", "k_00000001", 1)
    link(conn, "p_00000002", "k_00000001", 0)
    link(conn, "p_00000001", "k_00000002", 1)
    link(conn, "p_00000001", "k_00000003", 0)
    add_skill(conn, "s_00000001", "p1-a", "p_00000001")
    return a, ca, cards, host


async def test_plugin_off_voids_approvals_and_stops_process(pa):
    a, ca, cards, host = pa
    await a.set_enabled("p_00000001", False)
    assert ca.voided == ["k_00000002"] and host.stopped == ["k_00000002"] and cards.voided == ["c_k_00000002"]
    await a.set_enabled("p_00000002", False)
    assert ca.voided == ["k_00000002", "k_00000001"]


async def test_delete_keeps_shared_and_yours(pa, conn, home):
    a, ca, cards, host = pa
    prev = a.delete_preview("p_00000001")
    assert prev["skills"] == ["p1-a"] and [c["id"] for c in prev["remove"]] == ["k_00000002"]
    assert {(c["id"], c["why"]) for c in prev["keep"]} == {("k_00000001", "shared"), ("k_00000003", "yours")}
    await a.delete("p_00000001")
    assert ca.removed == ["k_00000002"]
    ps = PluginStore(conn, home)
    assert ps.get("p_00000001") is None and ps.links("p_00000002")[0]["created_by_plugin"] is True
    await a.delete("p_00000002")
    assert ca.removed == ["k_00000002", "k_00000001"]
    assert ConnectorStore(conn).get("k_00000003")["status"] == "authorized"


def test_single_part_deletions_recorded(pa, conn, home):
    a, *_ = pa
    with transaction(conn):
        a.note_skill_deleted_in_txn("s_00000001")
        a.note_connector_removed_in_txn("k_00000001")
    ps = PluginStore(conn, home)
    assert ps.get("p_00000001")["deleted_parts"] == [{"kind": "skill", "name": "p1-a"}, {"kind": "connector", "name": "k_00000001"}]
    assert ps.get("p_00000002")["deleted_parts"] == [{"kind": "connector", "name": "k_00000001"}]
    assert ps.plugins_of("k_00000001") == []


def test_next_steps(pa, conn):
    a, *_ = pa
    conn.execute("UPDATE connectors SET status='awaiting_login' WHERE id='k_00000002'")
    conn.execute("UPDATE plugins SET failed='[{\"name\": \"X\", \"why\": \"装不上\"}]' WHERE id='p_00000001'")
    steps = a.next_steps("p_00000001")
    assert {(s["connector_id"], s["state"]) for s in steps} == {("k_00000002", "awaiting_login"), (None, "failed")}
