import pytest

from megent.personas import DEFAULT_PERSONA, PersonaError, PersonaStore


@pytest.fixture
def ps(conn):
    return PersonaStore(conn)


def test_default_only(ps):
    assert [p.id for p in ps.list()] == [DEFAULT_PERSONA]
    assert ps.first_id() == DEFAULT_PERSONA


def test_create_validates_and_orders(ps):
    a = ps.create(" 小王 ", "我的助理")
    assert a.name == "小王" and a.about == "我的助理" and a.id.startswith("pe_") and len(a.id) == 11
    b = ps.create("阿杰")
    assert [p.name for p in ps.list()] == ["你", "小王", "阿杰"]
    for bad in ("", "  ", "x" * 31):
        with pytest.raises(PersonaError) as e:
            ps.create(bad)
        assert e.value.code == "bad_name"
    with pytest.raises(PersonaError) as e:
        ps.create("小王")
    assert e.value.code == "duplicate"
    with pytest.raises(PersonaError) as e:
        ps.create("新人", "y" * 201)
    assert e.value.code == "bad_about"


def test_move_changes_first(ps):
    a = ps.create("小王")
    ps.move(a.id, -1)
    assert ps.first_id() == a.id
    ps.move(a.id, -1)
    assert [p.name for p in ps.list()] == ["小王", "你"]
    ps.move(a.id, 1)
    assert [p.name for p in ps.list()] == ["你", "小王"]


def test_share_switch_only_for_others(ps):
    a = ps.create("小王")
    assert ps.update(a.id, share_work=True).share_work is True
    assert ps.update(a.id, share_work=False).share_work is False
    with pytest.raises(PersonaError) as e:
        ps.update(DEFAULT_PERSONA, share_work=True)
    assert e.value.code == "default"


def test_delete_rules(ps):
    a = ps.create("小王")
    with pytest.raises(PersonaError) as e:
        ps.mark_deleted(DEFAULT_PERSONA)
    assert e.value.code == "default"
    ps.mark_deleted(a.id)
    assert [p.id for p in ps.list()] == [DEFAULT_PERSONA]
    assert ps.get(a.id).deleted is True
    with pytest.raises(PersonaError) as e:
        ps.update(a.id, name="小张")
    assert e.value.code == "deleted"
    b = ps.create("小王")
    ps.move(b.id, -1)
    with pytest.raises(PersonaError) as e:
        ps.mark_deleted(b.id)
    assert e.value.code == "default"


def test_display_title(ps):
    a = ps.create("小王")
    assert ps.display_title(DEFAULT_PERSONA, "回邮件") == "回邮件"
    assert ps.display_title(None, "回邮件") == "回邮件"
    assert ps.display_title(a.id, "回邮件") == "小王 · 回邮件"
    ps.update(a.id, name="小李")
    assert ps.display_title(a.id, "回邮件") == "小李 · 回邮件"
    ps.mark_deleted(a.id)
    assert ps.display_title(a.id, "回邮件") == "小李 · 回邮件"
