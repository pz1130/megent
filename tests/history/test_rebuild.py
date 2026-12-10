# tests/history/test_rebuild.py
from agentscope.message import ToolResultState
from megent.history.rebuild import rebuild

def texts(msg):
    return [getattr(b, "text", None) for b in msg.content]

def test_tool_round_is_one_assistant_msg(history, seeded):
    s, _ = seeded([
        ("user", "读一下 a.txt"),
        ("text", "r1", "好的"),
        ("call", "r1", "c1", "Read", '{"file_path": "a.txt"}'),
        ("result", "r1", "c1", "Read", "内容", "success"),
        ("text", "r1", "读完了"),
    ])
    out = rebuild(history, s)
    assert out.summary == ""
    assert [m.role for m in out.context] == ["user", "assistant"]
    blocks = out.context[1].content
    assert [b.type for b in blocks] == ["text", "tool_call", "tool_result", "text"]
    assert blocks[1].id == "c1" and blocks[1].name == "Read" and blocks[1].input == '{"file_path": "a.txt"}'
    assert blocks[2].id == "c1" and blocks[2].output == "内容" and blocks[2].state == ToolResultState.SUCCESS

def test_two_replies_are_two_assistant_msgs(history, seeded):
    s, _ = seeded([("user", "a"), ("text", "r1", "x"), ("user", "b"), ("text", "r2", "y")])
    assert [m.role for m in rebuild(history, s).context] == ["user", "assistant", "user", "assistant"]

def test_compaction_replaces_older_entries(history, seeded):
    s, _ = seeded([("user", "旧1"), ("user", "旧2"), ("user", "保留"), ("compaction", "旧的摘要", 2), ("user", "新")])
    out = rebuild(history, s)
    assert out.summary == "旧的摘要"
    assert [texts(m)[0] for m in out.context] == ["保留", "新"]

def test_interrupted_and_switch_skipped(history, seeded):
    s, _ = seeded([("user", "hi"), ("interrupted", "r1", "半截"), ("switch",), ("text", "r2", "完整")])
    out = rebuild(history, s)
    assert [m.role for m in out.context] == ["user", "assistant"]
    assert texts(out.context[1]) == ["完整"]

def test_system_note_becomes_hint(history, seeded):
    s, _ = seeded([("user", "hi"), ("note", "恢复说明：上次停在第 2 步")])
    m = rebuild(history, s).context[1]
    assert m.role == "assistant" and m.name == "system" and m.content[0].type == "hint"

def test_deleted_user_message_marked(history, seeded):
    s, ids = seeded([("user", "秘密的事"), ("text", "r1", "ok")])
    history.delete(ids[0])
    assert texts(rebuild(history, s).context[0]) == ["[已删除]"]

def test_attachments_listed_with_container_paths(history):
    from megent.history.store import EntryKind
    s = history.new_session("t_1")
    history.append(s, EntryKind.USER_MESSAGE, {"text": "", "files": ["合同.pdf", "a-2.pdf"]}, role="user")      # 只发了文件
    history.append(s, EntryKind.USER_MESSAGE, {"text": "看看这个", "files": ["报告.docx"]}, role="user")
    first, second = rebuild(history, s).context
    assert texts(first) == ["（随消息附的文件，已放进工作目录：/workspace/合同.pdf、/workspace/a-2.pdf）"]
    assert texts(second) == ["看看这个", "（随消息附的文件，已放进工作目录：/workspace/报告.docx）"]
