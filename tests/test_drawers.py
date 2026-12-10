import pytest
from megent.drawers import Drawer, resolve_task_drawer, change_task_drawer, visible_drawers

@pytest.mark.parametrize("text,drawer,basis", [
    ("【工作】帮我把审计回复改短", Drawer.WORK, "said"),
    ("[work] summarise the ToR", Drawer.WORK, "said"),
    ("个人的事：订周六的餐厅", Drawer.PERSONAL, "said"),
    ("今晚吃什么", Drawer.PERSONAL, "default"),
    ("看看 Acme 续约的报价", Drawer.PERSONAL, "default_noted"),
    ("【工作】【个人】都有", Drawer.PERSONAL, "default_noted"),     # 两边的标记都有：当没说，并写明
])
def test_resolve(text, drawer, basis):
    c = resolve_task_drawer(text, work_words=["Acme"])
    assert (c.drawer, c.basis) == (drawer, basis)

def test_source_beats_default_but_not_said():
    assert resolve_task_drawer("看看这个", source_drawer=Drawer.WORK).basis == "source"
    assert resolve_task_drawer("【个人】看看这个", source_drawer=Drawer.WORK).drawer is Drawer.PERSONAL

def test_visible_drawers():
    assert visible_drawers(Drawer.WORK) == ("work", "both")

def test_change_task_drawer_logs_once(conn, new_task):
    t = new_task("x")
    assert change_task_drawer(conn, t.id, Drawer.WORK, via="client") is True
    assert change_task_drawer(conn, t.id, Drawer.WORK, via="client") is False      # 没变不记
    rows = conn.execute("SELECT object_type, object_id, from_drawer, to_drawer, via FROM drawer_changes").fetchall()
    assert rows == [("task", t.id, "personal", "work", "client")]
    assert conn.execute("SELECT drawer, drawer_basis FROM tasks WHERE id=?", (t.id,)).fetchone() == ("work", "changed")

def test_migration_adds_columns(conn):
    from megent.db import SCHEMA_VERSION
    assert SCHEMA_VERSION >= 8
    cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    assert {"drawer", "drawer_basis", "project"} <= cols
    assert "kind" in {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}


def test_work_hint_comes_from_given_words():
    assert resolve_task_drawer("帮我看下 Acme 的报价").basis == "default"
    assert resolve_task_drawer("帮我看下 acme 的报价", work_words=["Acme"]).basis == "default_noted"


def test_bank_markers_no_longer_choose_work():
    c = resolve_task_drawer("【银行】整理一下")
    assert c.drawer == Drawer.PERSONAL and c.basis == "default"
    assert resolve_task_drawer("【工作】整理一下").drawer == Drawer.WORK
