import pytest
from megent.history.store import EntryKind

META = {"slot": "work", "provider": "anthropic", "model": "m", "prompt_version": "stage0-1"}

def seed(history, session_id, items):
    """items: 依次是下面几种元组；返回每条的 entry id。
    ("user", text) | ("text", reply_key, text) | ("call", reply_key, call_id, name, input_json)
    ("result", reply_key, call_id, name, output, state) | ("compaction", summary, keep_from_index)
    ("note", text) | ("interrupted", reply_key, partial) | ("switch",)
    keep_from_index 是 items 里的下标，换算成那一条的 entry id。"""
    ids = []
    for it in items:
        k = it[0]
        if k == "user":
            ids.append(history.append(session_id, EntryKind.USER_MESSAGE, {"text": it[1], "files": []}, role="user"))
        elif k == "text":
            ids.append(history.append(session_id, EntryKind.MODEL_TEXT, {"text": it[2], **META}, role="assistant",
                                      as_msg_id=it[1], as_block_id=f"t{len(ids)}"))
        elif k == "call":
            ids.append(history.append(session_id, EntryKind.MODEL_TOOL_CALL, {"name": it[3], "input": it[4], **META},
                                      role="assistant", as_msg_id=it[1], as_block_id=it[2]))
        elif k == "result":
            ids.append(history.append(session_id, EntryKind.TOOL_RESULT, {"name": it[3], "output": it[4], "state": it[5]},
                                      role="tool", as_msg_id=it[1], as_block_id=it[2]))
        elif k == "compaction":
            ids.append(history.append(session_id, EntryKind.COMPACTION, {"summary": it[1], "keep_from": ids[it[2]]}, role="system"))
        elif k == "note":
            ids.append(history.append(session_id, EntryKind.SYSTEM_NOTE, {"text": it[1]}, role="system"))
        elif k == "interrupted":
            ids.append(history.append(session_id, EntryKind.INTERRUPTED, {"partial_text": it[2], **META}, role="assistant", as_msg_id=it[1]))
        elif k == "switch":
            ids.append(history.append(session_id, EntryKind.MODEL_SWITCH, {"from": {}, "to": {}}, role="system"))
    return ids

@pytest.fixture
def seeded(history):
    def _f(items):
        s = history.new_session("t_1")
        return s, seed(history, s, items)
    return _f
