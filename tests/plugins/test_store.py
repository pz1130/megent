import pytest

from megent.db import transaction
from megent.plugins.store import PluginStore
from megent.skills.fingerprint import skill_tree_sha256
from tests.plugins.helpers import LEGAL, make_tree


def test_place_swap_and_rows(conn, home, tmp_path):
    ps = PluginStore(conn, home)
    pid = ps.new_id()
    sha = ps.place_dir(pid, make_tree(tmp_path / "a", LEGAL))
    assert sha == skill_tree_sha256(ps.dir_of(pid))
    with pytest.raises(FileExistsError):
        ps.place_dir(pid, tmp_path / "a")
    with transaction(conn):
        ps.add_in_txn(pid=pid, name="commercial-legal", version="1.0.2", description="d", author="A", source="file",
                      url=None, drawer="work", tree_sha256=sha, skipped=[{"part": "hooks/hooks.json", "why": "plugin.skip.hooks"}], failed=[])
        ps.link_in_txn(pid, "k_00000001", orig_name="Slack", created=True, config_key="ck")
        ps.add_deleted_in_txn(pid, "skill", "x")
        ps.add_deleted_in_txn(pid, "skill", "x")
    row = ps.get(pid)
    assert row["enabled"] is True and row["skipped"][0]["why"] == "plugin.skip.hooks" and row["deleted_parts"] == [{"kind": "skill", "name": "x"}]
    assert ps.by_name("work", "commercial-legal")["id"] == pid and ps.plugins_of("k_00000001") == [pid]
    new_sha = ps.swap_dir(pid, make_tree(tmp_path / "b", {**LEGAL, "extra.txt": "x"}))
    assert new_sha != sha and (ps.dir_of(pid) / "extra.txt").exists()
    assert not any(p.name.startswith((".old-", ".incoming-")) for p in home.plugins_dir.iterdir())
    with transaction(conn):
        ps.delete_row_in_txn(pid)
    ps.remove_dir(pid)
    assert ps.get(pid) is None and ps.links(pid) == [] and not ps.dir_of(pid).exists()
