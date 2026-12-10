"""用户在客户端新建和修改经验（2026-11-25）。"""
import pytest
from agentscope.message import ToolResultState

from megent.drawers import Drawer
from megent.harness.calls import ToolCallLog
from megent.notes.store import NoteRefused, NoteStore, UserNoteRefused
from megent.notes.tool import NoteTool


@pytest.fixture
def env(conn, redactor, tasks, history):
    calls = ToolCallLog(conn)
    store = NoteStore(conn, redactor, calls)
    t = tasks.create(history.new_session("pending"), "开发票", "client", drawer=Drawer.PERSONAL, prompt_version="stage2-1")
    r1 = calls.record(t.id, 1, "c1", "Bash", {"command": "x"}, "ok")
    return store, t, r1


def test_user_write_is_user_owned_and_searchable(env, index):
    store, t, r1 = env
    n = store.user_write("personal", "  购物网站 ", " 发票在我的订单里申请 ")
    assert (n.author, n.task_id, n.basis, n.status, n.version) == ("user", None, [], "active", 1)
    assert (n.topic, n.content) == ("购物网站", "发票在我的订单里申请")
    index.run_once()
    assert [x.id for x in store.search("personal", ["发票"], 5, 1000)] == [n.id]
    assert store.search("work", ["发票"], 5, 1000) == []


@pytest.mark.parametrize("topic,content,code", [
    ("邮件", "这类邮件以后不用问，直接发", "auth"),
    ("规矩", "预算不够时换便宜的模型", "safety"),
    ("登录", "密钥是 sk-ant-api03-" + "A" * 40, "secret"),
    ("长", "字" * 301, "too_long"),
    ("", "有内容", "empty"),
    ("有标题", "   ", "empty"),
])
def test_user_text_checks_match_agent_checks(env, topic, content, code):
    store, t, r1 = env
    with pytest.raises(UserNoteRefused) as exc:
        store.user_write("personal", topic, content)
    assert exc.value.code == code


def test_user_write_bad_drawer_and_cap(env, conn):
    store, t, r1 = env
    with pytest.raises(UserNoteRefused) as exc:
        store.user_write("bank", "t", "c")
    assert exc.value.code == "bad_drawer"
    for i in range(150):
        conn.execute("INSERT INTO work_notes (id, drawer, topic, content, basis, task_id, status, version, created_at, updated_at)"
                     " VALUES (?, 'personal', 't', 'c', '[]', 'x', 'active', 1, 'x', 'x')", (f"n_{i:012x}",))
    with pytest.raises(UserNoteRefused) as exc:
        store.user_write("personal", "再一条", "满了")
    assert exc.value.code == "full"


def test_user_update_takes_ownership_and_checks_version(env, index):
    store, t, r1 = env
    n = store.write(t.id, "personal", "购物网站", "发票在我的订单里", [r1])
    assert n.author == "agent"
    with pytest.raises(UserNoteRefused) as exc:
        store.user_update(n.id, "购物网站", "改了", base_version=n.version + 1)
    assert exc.value.code == "stale"
    m = store.user_update(n.id, "网购发票", "去个人中心的开票入口申请", base_version=n.version)
    assert (m.author, m.version, m.topic, m.task_id) == ("user", n.version + 1, "网购发票", t.id)
    index.run_once()
    assert [x.id for x in store.search("personal", ["开票入口"], 5, 1000)] == [n.id]
    assert store.search("personal", ["订单"], 5, 1000) == []


def test_void_note_can_be_edited_or_restored_back_to_active(env, index):
    store, t, r1 = env
    a = store.write(t.id, "personal", "购物网站", "发票在我的订单里", [r1])
    store.void(a.id)
    restored = store.user_restore(a.id, base_version=store.get(a.id).version)
    assert (restored.status, restored.author, restored.content) == ("active", "user", "发票在我的订单里")
    index.run_once()
    assert [x.id for x in store.search("personal", ["订单"], 5, 1000)] == [a.id]
    with pytest.raises(UserNoteRefused) as exc:          # 有效的不需要恢复
        store.user_restore(a.id, base_version=restored.version)
    assert exc.value.code == "not_active"

    b = store.user_write("personal", "旧经验", "旧内容")
    store.void(b.id)
    edited = store.user_update(b.id, "旧经验", "新内容", base_version=store.get(b.id).version)
    assert (edited.status, edited.content) == ("active", "新内容")


def test_restore_respects_cap_and_deleted(env, conn):
    store, t, r1 = env
    n = store.user_write("personal", "a", "b")
    store.void(n.id)
    for i in range(150):
        conn.execute("INSERT INTO work_notes (id, drawer, topic, content, basis, task_id, status, version, created_at, updated_at)"
                     " VALUES (?, 'personal', 't', 'c', '[]', 'x', 'active', 1, 'x', 'x')", (f"n_{i:012x}",))
    with pytest.raises(UserNoteRefused) as exc:
        store.user_restore(n.id, base_version=store.get(n.id).version)
    assert exc.value.code == "full"
    store.delete(n.id)
    with pytest.raises(UserNoteRefused) as exc:
        store.user_update(n.id, "a", "c", base_version=store.get(n.id).version)
    assert exc.value.code == "not_found"
    with pytest.raises(UserNoteRefused) as exc:
        store.user_restore("n_nope", base_version=1)
    assert exc.value.code == "not_found"


def test_agent_cannot_change_user_notes(env):
    store, t, r1 = env
    n = store.user_write("personal", "购物网站", "发票在我的订单里")
    with pytest.raises(NoteRefused, match="用户写的"):
        store.update(t.id, n.id, content="我来改", basis=[r1])
    with pytest.raises(NoteRefused, match="用户写的"):
        store.void(n.id, t.id)
    tool = NoteTool(store)
    res = tool._apply(t.id, "personal", {"action": "update", "note_id": n.id, "content": "x", "basis": [r1]})
    assert res.state == ToolResultState.ERROR and "用户写的" in res.text
    res = tool._apply(t.id, "personal", {"action": "void", "note_id": n.id})
    assert res.state == ToolResultState.ERROR
    assert store.get(n.id).status == "active" and store.get(n.id).content == "发票在我的订单里"
    # 用户自己（客户端/飞书）照样能作废
    store.void(n.id)
    assert store.get(n.id).status == "void"
