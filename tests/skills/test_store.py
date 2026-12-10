import pytest

from megent.db import transaction
from megent.skills.pack import find_packs
from megent.skills.store import SkillStore
from tests.skills.test_pack import SKILL, make_pack


@pytest.fixture
def store(conn, home):
    return SkillStore(conn, home)


def add(store, conn, tmp_path, name, drawer="work", desc="d", body="正文", from_others=True):
    src = make_pack(tmp_path / name, name, f"---\nname: {name}\ndescription: {desc}\n---\n{body}\n")
    [info] = find_packs(src.parent)
    with transaction(conn):
        return store.add_in_txn(info, drawer=drawer, origin="file", origin_url=None, from_others=from_others)


def test_add_copies_read_only_and_fingerprints(store, conn, tmp_path):
    sid = add(store, conn, tmp_path, "ppt-maker")
    row = store.get(sid)
    d = store.dir_of(sid)
    assert row["name"] == "ppt-maker" and (d / "SKILL.md").is_file()
    assert (d / "SKILL.md").stat().st_mode & 0o222 == 0
    assert row["tree_sha256"] and row["has_scripts"] == 1


def test_find_filters_drawer_and_switch_and_pages(store, conn, tmp_path):
    for i in range(25):
        add(store, conn, tmp_path, f"skill-{i:02d}", desc=f"做第 {i} 种东西")
    add(store, conn, tmp_path, "weekly-report", desc="写周报的做法", body="每周五汇总")
    add(store, conn, tmp_path, "other-drawer", drawer="personal", desc="写周报")
    page1, total = store.find("work", "", 1)
    assert total == 26 and len(page1) == 20
    hits, n = store.find("work", "周报", 1)
    assert [h["name"] for h in hits] == ["weekly-report"] and n == 1
    with transaction(conn):
        store.set_enabled_in_txn(hits[0]["id"], False)
    assert store.find("work", "周报", 1) == ([], 0)


def test_delete_keeps_uses_snapshot(store, conn, tmp_path, new_task):
    sid = add(store, conn, tmp_path, "ppt-maker")
    t = new_task()
    with transaction(conn):
        store.record_use_in_txn(t.id, store.get(sid), "SkillCopy")
    store.delete(sid)
    assert store.get(sid) is None and not store.dir_of(sid).exists()
    [u] = store.uses_of_task_chain(t.id)
    assert (u["name"], u["from_others"], u["tool"]) == ("ppt-maker", 1, "SkillCopy")
