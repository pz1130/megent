import json
from megent.history.store import EntryKind, TOOL_RESULT_MAX_CHARS

META = {"slot": "work", "provider": "anthropic", "model": "m", "prompt_version": "stage0-1"}

def test_append_links_parent_and_moves_cursor(history):
    s = history.new_session("t_1")
    a = history.append(s, EntryKind.USER_MESSAGE, {"text": "hi", "files": []}, role="user", channel="client")
    b = history.append(s, EntryKind.MODEL_TEXT, {"text": "yo", **META}, role="assistant", as_msg_id="r1", as_block_id="0")
    assert history.get(a).parent_id is None
    assert history.get(b).parent_id == a
    assert [e.id for e in history.path_to_root(s)] == [a, b]
    assert history.get(a).channel == "client"

def test_sessions_are_independent(history):
    s1, s2 = history.new_session("t_1"), history.new_session("t_2")
    history.append(s1, EntryKind.USER_MESSAGE, {"text": "1", "files": []}, role="user")
    history.append(s2, EntryKind.USER_MESSAGE, {"text": "2", "files": []}, role="user")
    assert [e.content["text"] for e in history.path_to_root(s1)] == ["1"]

def test_delete_keeps_node_blanks_content(history):
    s = history.new_session("t_1")
    a = history.append(s, EntryKind.USER_MESSAGE, {"text": "x", "files": []}, role="user")
    b = history.append(s, EntryKind.MODEL_TEXT, {"text": "y", **META}, role="assistant", as_msg_id="r1", as_block_id="0")
    history.delete(a)
    e = history.get(a)
    assert e.deleted and e.content == {"deleted": True}
    assert history.get(b).parent_id == a

def test_redacts_before_write(history, conn):
    s = history.new_session("t_1")
    history.append(s, EntryKind.USER_MESSAGE, {"text": "my key sk-ant-api03-" + "a" * 40, "files": []}, role="user")
    raw = conn.execute("SELECT content FROM entries").fetchone()[0]
    assert "sk-ant-api03" not in raw and "[已脱敏:anthropic]" in raw

def test_compaction_is_system_role(history):
    s = history.new_session("t_1")
    e = history.get(history.append(s, EntryKind.COMPACTION, {"summary": "…", "keep_from": 1}, role="system"))
    assert e.role == "system" and e.kind is EntryKind.COMPACTION

def test_non_utf8_and_huge_tool_output(history):
    s = history.new_session("t_1")
    blob = b"\xff\xfe" + b"A" * 3_000_000
    eid = history.append(s, EntryKind.TOOL_RESULT, {"name": "Bash", "output_bytes": blob, "state": "success"},
                         role="tool", as_msg_id="r1", as_block_id="c1")
    e = history.get(eid)
    assert len(e.content["output"]) == TOOL_RESULT_MAX_CHARS
    assert e.content["truncated_from"] == 3_000_002
    assert "output_bytes" not in e.content
    json.dumps(e.content)        # 能正常序列化

def test_private_key_across_truncation_boundary_redacted(history, conn):
    s = history.new_session("t_1")
    pem = "-----BEGIN PRIVATE KEY-----\n" + "M" * 100 + "\n-----END PRIVATE KEY-----"
    out = "x" * (TOOL_RESULT_MAX_CHARS - 50) + pem + "y" * 1000     # 私钥从第 19,950 个字开始，跨过截断处
    eid = history.append(s, EntryKind.TOOL_RESULT, {"name": "Bash", "output": out, "state": "success"},
                         role="tool", as_msg_id="r1", as_block_id="c1")
    raw = conn.execute("SELECT content FROM entries WHERE id = ?", (eid,)).fetchone()[0]
    assert "MMMM" not in raw and "PRIVATE KEY" not in raw            # 先截再脱敏的话，这两样都会留下
    e = history.get(eid)
    assert "[已脱敏:private_key]" in e.content["output"]
    assert len(e.content["output"]) == TOOL_RESULT_MAX_CHARS and e.content["truncated_from"] > TOOL_RESULT_MAX_CHARS

def test_tool_call_input_stays_valid_json(history):
    s = history.new_session("t_1")
    eid = history.append(s, EntryKind.MODEL_TOOL_CALL, {"name": "Bash", "input": '{"command":"echo token=abcdefghijk"}', **META},
                         role="assistant", as_msg_id="r1", as_block_id="c1")
    assert json.loads(history.get(eid).content["input"]) == {"command": "echo token=[已脱敏:assignment]"}

def test_find_tool_call(history):
    s = history.new_session("t_1")
    c = history.append(s, EntryKind.MODEL_TOOL_CALL, {"name": "Read", "input": "{}", **META},
                       role="assistant", as_msg_id="r1", as_block_id="call_1")
    assert history.find_tool_call(s, "call_1").id == c
    assert history.find_tool_call(s, "call_2") is None


def test_append_and_delete_enqueue_index(history, conn):
    s = history.new_session("t_1")
    eid = history.append(s, EntryKind.USER_MESSAGE, {"text": "x", "files": []}, role="user")
    history.delete(eid)
    assert conn.execute("SELECT target, object_id FROM index_jobs ORDER BY id").fetchall() == \
        [("history", str(eid)), ("history", str(eid))]
