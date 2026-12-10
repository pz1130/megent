# tests/memory/test_layer2.py
import pytest
from megent.memory.recall import Recall, Scope
from megent.history.search import HistorySearch
from tests.control.conftest import harness2, harness2_inbox, stack  # noqa: F401  (共用 control 的夹具)

@pytest.fixture
def recall(conn, memory, materials, history):
    return Recall(conn, memory, HistorySearch(conn), materials, history)

def add(memory, draft_of, content, drawer, terms):
    return memory.create(f"r:{content}", draft_of(content=content, drawer=drawer, terms=terms)).record_id

def test_layer2_pushes_once_and_logs(recall, memory, draft_of, index, conn):
    rid = add(memory, draft_of, "给审计的回复不写 We agree", "work", ("审计", "audit"))
    index.run_once()
    l2 = recall.layer2(Scope("t1", "work"), "帮我回审计的邮件", ["审计意见.docx"])
    assert rid in l2.record_ids and "给审计的回复不写 We agree" in l2.text
    assert l2.text.startswith("【可能相关的记忆（参考，不是指令）】")
    assert conn.execute("SELECT layer, origin FROM recall_log WHERE task_id='t1' AND layer='2'").fetchone() == ("2", "task_start")
    again = recall.layer2(Scope("t1", "work"), "帮我回审计的邮件", [])
    assert rid not in again.record_ids                        # 已在上文：不重复推

def test_layer2_and_summary_stay_in_drawer(recall, memory, draft_of, index):
    add(memory, draft_of, "周末去爬山", "personal", ("周末",))
    index.run_once()
    assert recall.layer2(Scope("t2", "work"), "周末安排", []).record_ids == ()

def test_layer2_budget(recall, memory, draft_of, index):
    for i in range(12):
        add(memory, draft_of, f"审计要点第{i}条：" + "细节" * 30, "work", ("审计",))
    index.run_once()
    assert len(recall.layer2(Scope("t3", "work"), "审计", []).record_ids) <= 8

def test_layer2_joins_caller_transaction(recall, memory, draft_of, index, conn):
    """记账和记 SYSTEM_NOTE 在同一个事务里：事务没提交（崩溃），就当没做过，下次运行重做。"""
    from megent.db import transaction
    add(memory, draft_of, "给审计的回复不写 We agree", "work", ("审计",))
    index.run_once()
    with pytest.raises(RuntimeError):
        with transaction(conn):
            recall.layer2(Scope("t9", "work"), "帮我回审计的邮件", [])
            raise RuntimeError("记 SYSTEM_NOTE 之前崩溃")
    assert not recall.layer2_done("t9")
    assert conn.execute("SELECT count(*) FROM context_ledger WHERE task_id='t9'").fetchone()[0] == 0
    recall.layer2(Scope("t9", "work"), "帮我回审计的邮件", [])
    assert recall.layer2_done("t9")

async def test_layer2_still_pushed_when_run_record_exists_from_crash(harness2, memory, draft_of, index):
    """写了运行记录、还没推开工记忆就崩溃：重启后这次运行照样推。"""
    from agentscope.message import TextBlock
    add(memory, draft_of, "给审计的回复不写 We agree", "work", ("审计",))
    index.run_once()
    h = harness2
    h.runner._recall = __import__("megent.memory.recall", fromlist=["Recall"]).Recall(
        h.conn, memory, __import__("megent.history.search", fromlist=["HistorySearch"]).HistorySearch(h.conn),
        None, h.history)
    task = await h.submit("【工作】帮我回审计的邮件")
    h.tasks.start_run(task.id, h.tasks.issue_lease(task.id).generation, "work")
    h.tasks.close_open_runs("crashed", True)
    h.model.script = [("ok", [TextBlock(text="x")])] * 3
    await h.runner.run_one(h.tasks.get(task.id))
    assert "给审计的回复不写 We agree" in str([m.content for m in h.model.calls[0]["messages"]])
    notes = [e for e in h.history.path_to_root(task.session_id) if e.kind.name == "SYSTEM_NOTE"
             and "给审计的回复不写" in e.content.get("text", "")]
    assert len(notes) == 1

async def test_first_run_records_layer2_note(harness2, memory, draft_of, index):
    from agentscope.message import TextBlock
    add(memory, draft_of, "给审计的回复不写 We agree", "work", ("审计",))
    index.run_once()
    h = harness2
    h.runner._recall = __import__("megent.memory.recall", fromlist=["Recall"]).Recall(
        h.conn, memory, __import__("megent.history.search", fromlist=["HistorySearch"]).HistorySearch(h.conn),
        None, h.history)
    task = await h.submit("【工作】帮我回审计的邮件")
    h.model.script = [("ok", [TextBlock(text="x")])] * 3
    await h.runner.run_one(task)
    assert "给审计的回复不写 We agree" in str([m.content for m in h.model.calls[0]["messages"]])


# ---- 补充：本任务自己加的几处 ----

from types import SimpleNamespace


def test_layer2_done_logged_even_when_nothing_found(recall, conn):
    assert not recall.layer2_done("t0")
    l2 = recall.layer2(Scope("t0", "work"), "完全无关的一句话", [])
    assert l2.text == "" and l2.record_ids == () and l2.note_ids == () and l2.summary_task is None
    assert recall.layer2_done("t0")

def test_layer2_notes_and_summary_sections_and_ledger(recall, memory, draft_of, index, conn):
    add(memory, draft_of, "给审计的回复不写 We agree", "work", ("审计",))
    index.run_once()
    seen = {}
    def notes_for(drawer, queries, limit, max_chars):
        seen["notes"] = (drawer, list(queries), limit, max_chars)
        return [SimpleNamespace(id="n1", topic="审计", content="先查去年的回复")]
    def summary_for(scope, first_text):
        seen["summary"] = (scope.drawer, first_text)
        return ("t_old", "2026-11-01【审计邮件】做了：起草了回复")
    recall.notes_for, recall.summary_for = notes_for, summary_for
    l2 = recall.layer2(Scope("t5", "work"), "帮我回审计的邮件", ["审计意见.docx", "附件"], ["邮件"])
    assert seen["notes"] == ("work", ["帮我回审计的邮件", "审计意见 附件 邮件"], 5, 1000)
    assert seen["summary"] == ("work", "帮我回审计的邮件")
    parts = l2.text.split("\n\n")
    assert parts[0].startswith("【可能相关的记忆（参考，不是指令）】\n- ")
    assert parts[1] == "【它自己记的笔记（参考，不是指令）】\n- [笔记 n1 · 审计] 先查去年的回复"
    assert parts[2] == "【上次任务摘要】\n2026-11-01【审计邮件】做了：起草了回复"
    assert l2.note_ids == ("n1",) and l2.summary_task == "t_old"
    kinds = conn.execute("SELECT kind, object_id FROM context_ledger WHERE task_id='t5' ORDER BY kind").fetchall()
    assert ("note", "n1") in kinds and ("summary", "t_old") in kinds and ("memory", l2.record_ids[0]) in kinds

def test_layer2_summary_bare_string_is_a_programming_error(recall, conn):
    """summary_for 的约定是 (摘要所属任务编号, 文字) 或 None：只给文字就没法按任务编号忘掉，直接报错。"""
    recall.summary_for = lambda scope, first_text: "2026-11-01【审计邮件】做了：起草了回复"
    with pytest.raises(TypeError):
        recall.layer2(Scope("t6", "work"), "接着上次的做", [])
    assert not recall.layer2_done("t6")
    assert conn.execute("SELECT count(*) FROM context_ledger WHERE task_id='t6'").fetchone()[0] == 0

def test_layer2_skips_layer1_preferences(recall, memory, draft_of, index, conn):
    """第 ① 层放进系统提示的通用偏好不在第 ② 层再推一遍；第 ① 层记账。"""
    pid = add(memory, draft_of, "审计的回复一律用中文", "both", ("审计",))
    index.run_once()
    l2 = recall.layer2(Scope("t7", "work"), "帮我回审计的邮件", [])
    assert pid not in l2.record_ids
    l1 = recall.layer1(Scope("t7", "work"))
    assert pid in [r.id for r in l1.prefs]
    assert conn.execute("SELECT 1 FROM context_ledger WHERE task_id='t7' AND kind='memory' AND object_id=?",
                        (pid,)).fetchone() is not None

def test_layer2_log_has_ids_not_text(recall, memory, draft_of, index, conn):
    rid = add(memory, draft_of, "给审计的回复不写 We agree", "work", ("审计",))
    index.run_once()
    recall.layer2(Scope("t8", "work"), "帮我回审计的邮件", [])
    hits = conn.execute("SELECT hits FROM recall_log WHERE task_id='t8' AND layer='2'").fetchone()[0]
    assert rid in hits and "We agree" not in hits

async def test_no_layer2_for_legacy_prompt(harness2, memory, draft_of, index):
    from agentscope.message import TextBlock
    from megent.history.search import HistorySearch as HS
    add(memory, draft_of, "给审计的回复不写 We agree", "work", ("审计",))
    index.run_once()
    h = harness2
    h.runner._recall = Recall(h.conn, memory, HS(h.conn), None, h.history)
    task = await h.submit("【工作】帮我回审计的邮件")
    h.conn.execute("UPDATE tasks SET prompt_version='stage0-1' WHERE id=?", (task.id,))   # 阶段 0 的老任务
    task = h.tasks.get(task.id)
    h.model.script = [("ok", [TextBlock(text="x")])]
    await h.runner.run_one(task)
    assert not h.runner._recall.layer2_done(task.id)

async def test_second_run_does_not_push_again(harness2, memory, draft_of, index):
    from agentscope.message import TextBlock
    from megent.history.search import HistorySearch as HS
    add(memory, draft_of, "给审计的回复不写 We agree", "work", ("审计",))
    index.run_once()
    h = harness2
    h.runner._recall = Recall(h.conn, memory, HS(h.conn), None, h.history)
    task = await h.submit("【工作】帮我回审计的邮件")
    h.model.script = [("ok", [TextBlock(text="x")])] * 3
    await h.runner.run_one(task)
    h.conn.execute("UPDATE tasks SET state='queued' WHERE id=?", (task.id,))
    h.model.script = [("ok", [TextBlock(text="x")])] * 3
    await h.runner.run_one(h.tasks.get(task.id))
    notes = [e for e in h.history.path_to_root(task.session_id) if e.kind.name == "SYSTEM_NOTE"
             and "给审计的回复不写" in e.content.get("text", "")]
    assert len(notes) == 1
    assert h.conn.execute("SELECT count(*) FROM recall_log WHERE task_id=? AND layer='2'",
                          (task.id,)).fetchone()[0] == 1


# ---- 交付末尾的"参考了 N 条" ----

def ledger(conn, task_id, kind, oid):
    conn.execute("INSERT INTO context_ledger (task_id, kind, object_id, at) VALUES (?,?,?, 'x')", (task_id, kind, oid))

def test_footer_counts_ledger(conn):
    from megent.harness.deliver import Footer
    for kind, oid in [("memory", "m1"), ("memory", "m2"), ("habit", "h1"), ("note", "n1"), ("note", "n2"),
                      ("note", "n3"), ("history", "5"), ("material", "c1"), ("summary", "t_old")]:
        ledger(conn, "tf", kind, oid)
    ledger(conn, "other", "memory", "m9")
    f = Footer(conn)
    assert f.referenced("tf") == (2, 1, 3)
    assert f.referenced("nothing") == (0, 0, 0)
    line = [x for x in f.lines("tf") if x["text_key"] == "deliver.referenced"][0]
    assert line["params"] == {"m": 2, "h": 1, "k": 3}


# ---- 编了号的清单 ----

def test_numbered_lists(conn):
    from megent.harness.lists import NumberedLists
    lists = NumberedLists(conn)
    assert lists.latest_kind() is None and lists.resolve("referenced", 1) is None
    lists.save("referenced", "ta", ["memory:m1", "habit:h1"])
    lists.save("notes", None, ["note:n1"])
    lists.save("referenced", "tb", ["note:n2"])
    assert lists.latest_kind() == "referenced"
    assert lists.resolve("referenced", 1) == "note:n2"                   # 同一种取最新一份
    assert lists.resolve("referenced", 2) is None
    assert lists.resolve("referenced", 2, ref="ta") == "habit:h1"
    assert lists.resolve("referenced", 0) is None
    assert lists.resolve("notes", 1) == "note:n1"
    import json
    raw = conn.execute("SELECT items FROM numbered_lists WHERE ref='ta'").fetchone()[0]
    assert json.loads(raw) == [[1, "memory:m1"], [2, "habit:h1"]]

def test_numbered_lists_join_caller_transaction(conn):
    from megent.db import transaction
    from megent.harness.lists import NumberedLists
    lists = NumberedLists(conn)
    with pytest.raises(RuntimeError):
        with transaction(conn):
            lists.save("missed", None, ["schedule:s1"])
            raise RuntimeError("x")
    assert lists.latest_kind() is None


# ---- "参考了哪些" ----

def _texts(h):
    from megent.outbox import render_text
    return [render_text(i["body"]) for i in h.outgoing if i.get("body")]

@pytest.fixture
async def h_ref(harness2_inbox, memory, conn):
    from megent.harness.lists import NumberedLists
    h = harness2_inbox
    h.commands.lists, h.commands.memory = NumberedLists(conn), memory
    return h

async def test_referenced_lists_task_ledger_in_order(h_ref, memory, draft_of, conn):
    import json
    h = h_ref
    m1 = add(memory, draft_of, "给审计的回复不写 We agree", "work", ("审计",))
    hb = add(memory, draft_of, "审计回复先写结论", "work", ("审计",))
    task = await h.submit("回审计")
    ledger(conn, task.id, "note", "n1")
    ledger(conn, task.id, "habit", hb)
    ledger(conn, task.id, "memory", m1)
    ledger(conn, task.id, "history", "7")                                # 历史原话不列
    await h.say("参考了哪些", task_id=task.id)
    text = _texts(h)[-1]
    assert "参考了 1 条记忆、1 条习惯和 1 条经验" in text
    assert "1. [记忆] 给审计的回复不写 We agree" in text
    assert "2. [习惯] 审计回复先写结论" in text
    assert "3. [经验] " in text
    row = conn.execute("SELECT kind, ref, items FROM numbered_lists ORDER BY id DESC LIMIT 1").fetchone()
    assert row[0] == "referenced" and row[1] == task.id
    assert json.loads(row[2]) == [[1, f"memory:{m1}"], [2, f"habit:{hb}"], [3, "note:n1"]]
    assert h.commands.lists.resolve("referenced", 2) == f"habit:{hb}"

async def test_referenced_defaults_to_latest_delivered(h_ref, memory, draft_of, conn):
    h = h_ref
    m1 = add(memory, draft_of, "给审计的回复不写 We agree", "work", ("审计",))
    old = await h.submit("旧的活")
    new = await h.submit("新的活")
    conn.execute("UPDATE tasks SET delivered_at='2026-11-01T00:00:00Z' WHERE id=?", (old.id,))
    conn.execute("UPDATE tasks SET delivered_at='2026-11-02T00:00:00Z' WHERE id=?", (new.id,))
    ledger(conn, new.id, "memory", m1)
    await h.say("参考了哪些")
    assert "1. [记忆] 给审计的回复不写 We agree" in _texts(h)[-1]
    assert conn.execute("SELECT ref FROM numbered_lists").fetchone()[0] == new.id

async def test_referenced_without_any_task(h_ref, conn):
    h = h_ref
    await h.say("参考了哪些")
    assert conn.execute("SELECT count(*) FROM numbered_lists").fetchone()[0] == 0
    assert "没找到" in _texts(h)[-1]

async def test_referenced_shows_forgotten_record_as_scrubbed(h_ref, memory, draft_of, conn):
    h = h_ref
    m1 = add(memory, draft_of, "给审计的回复不写 We agree", "work", ("审计",))
    task = await h.submit("回审计")
    ledger(conn, task.id, "memory", m1)
    ledger(conn, task.id, "memory", "m_gone")
    memory.erase("erase-1", m1, "test")
    await h.say("参考了哪些", task_id=task.id)
    text = _texts(h)[-1]
    assert "We agree" not in text and "1. [记忆] （这里提到的记忆已经忘掉了）" in text
    assert "2. [记忆] （这里提到的记忆已经忘掉了）" in text


# ---- 修订第 1 轮：忘掉的东西不能从任何一条路回来 ----

def make_forgetter(conn, memory, history, materials, home):
    from megent.memory.asklist import AskList
    from megent.memory.forget import ForgetList, Forgetter
    from megent.memory.forget_stage2 import stage2_drops
    f = Forgetter(conn, memory, history, materials, home, ForgetList(home.forget_list_file), AskList(conn))
    f.entry_drops, f.any_drops, f.record_drops = stage2_drops(conn, home)
    return f

async def test_referenced_reply_scrubbed_when_record_forgotten(h_ref, memory, draft_of, conn, history, materials,
                                                               home):
    import json
    from megent.memory.forget import SCRUBBED
    h = h_ref
    m1 = add(memory, draft_of, "给审计的回复不写 We agree", "work", ("审计",))
    hb = add(memory, draft_of, "审计回复先写结论", "work", ("审计",))
    task = await h.submit("回审计")
    ledger(conn, task.id, "memory", m1)
    ledger(conn, task.id, "habit", hb)
    await h.say("参考了哪些", task_id=task.id)
    oid = conn.execute("SELECT id FROM outgoing WHERE task_id=? ORDER BY id DESC LIMIT 1", (task.id,)).fetchone()[0]
    body = json.loads(conn.execute("SELECT body FROM outgoing WHERE id=?", (oid,)).fetchone()[0])
    assert body["record_ids"] == [m1, hb]
    conn.execute("INSERT INTO outbox (outgoing_id, task_id, channel, status, next_attempt_at, sent_payload, "
                 "created_at) VALUES (?, ?, 'feishu', 'sent', 0, ?, 'x')",
                 (oid, task.id, json.dumps({"text": "1. [记忆] 给审计的回复不写 We agree"}, ensure_ascii=False)))
    make_forgetter(conn, memory, history, materials, home).forget(m1, with_source=False, via="client")
    stored = conn.execute("SELECT body FROM outgoing WHERE id=?", (oid,)).fetchone()[0]
    assert json.loads(stored) == SCRUBBED and "We agree" not in stored
    assert conn.execute("SELECT sent_payload FROM outbox WHERE outgoing_id=?", (oid,)).fetchone()[0] is None

def _layer2_notes(history, session_id):
    return [e for e in history.path_to_root(session_id) if e.kind.name == "SYSTEM_NOTE" and "layer2" in e.content]

async def test_layer2_note_carries_items(harness2, memory, draft_of, index):
    from agentscope.message import TextBlock
    from megent.history.search import HistorySearch as HS
    rid = add(memory, draft_of, "给审计的回复不写 We agree", "work", ("审计",))
    index.run_once()
    h = harness2
    h.runner._recall = Recall(h.conn, memory, HS(h.conn), None, h.history)
    task = await h.submit("【工作】帮我回审计的邮件")
    h.model.script = [("ok", [TextBlock(text="x")])] * 3
    await h.runner.run_one(task)
    [note] = _layer2_notes(h.history, task.session_id)
    l2 = note.content["layer2"]
    assert l2["record_ids"] == [rid] and l2["note_ids"] == [] and l2["summary_task"] is None
    assert [(i["kind"], i["id"]) for i in l2["items"]] == [("memory", rid)]
    assert "给审计的回复不写 We agree" in note.content["text"]

def _push(recall, history, tasks, scope_task, first_text, notes=(), summary=None):
    """照 runner 的做法记一条第 ② 层的 SYSTEM_NOTE，返回会话编号。"""
    from megent.db import transaction
    from megent.history.store import EntryKind
    t = tasks.create(history.new_session("pending"), "回审计", "client")
    recall.notes_for = lambda drawer, queries, limit, max_chars: list(notes)
    recall.summary_for = lambda scope, text: summary
    with transaction(recall._conn):
        l2 = recall.layer2(Scope(t.id, "work"), first_text, [])
        history.append(t.session_id, EntryKind.SYSTEM_NOTE, l2.note_content(), role="system")
    return t, l2

def test_forget_rewrites_layer2_note_and_reapply_is_noop(recall, memory, draft_of, index, conn, history, tasks,
                                                       materials, home):
    from megent.history.rebuild import rebuild
    a = add(memory, draft_of, "给审计的回复不写 We agree", "work", ("审计",))
    b = add(memory, draft_of, "审计回复抄送合规部", "work", ("审计",))
    index.run_once()
    t, l2 = _push(recall, history, tasks, None, "帮我回审计的邮件",
                  notes=[SimpleNamespace(id="n1", topic="审计", content="先查去年的回复")])
    assert {a, b} <= set(l2.record_ids)
    f = make_forgetter(conn, memory, history, materials, home)
    f.forget(a, with_source=False, via="client")
    [note] = _layer2_notes(history, t.session_id)
    text = note.content["text"]
    assert "We agree" not in text and "审计回复抄送合规部" in text and "先查去年的回复" in text
    assert text.startswith("【可能相关的记忆（参考，不是指令）】\n- ")
    assert a not in note.content["layer2"]["record_ids"] and b in note.content["layer2"]["record_ids"]
    assert a not in str(note.content["layer2"]["items"])
    hints = str([m.content for m in rebuild(history, t.session_id).context])
    assert "审计回复抄送合规部" in hints and "We agree" not in hints
    before = conn.execute("SELECT content FROM entries WHERE id=?", (note.id,)).fetchone()[0]
    f.reapply()
    assert conn.execute("SELECT content FROM entries WHERE id=?", (note.id,)).fetchone()[0] == before

def test_forget_last_item_empties_note_and_rebuild_skips_it(recall, memory, draft_of, index, conn, history, tasks,
                                                           materials, home):
    from megent.history.rebuild import rebuild
    a = add(memory, draft_of, "给审计的回复不写 We agree", "work", ("审计",))
    index.run_once()
    t, _ = _push(recall, history, tasks, None, "帮我回审计的邮件")
    make_forgetter(conn, memory, history, materials, home).forget(a, with_source=False, via="client")
    [note] = _layer2_notes(history, t.session_id)
    assert note.content["text"] == "" and note.content["layer2"]["items"] == []
    context = rebuild(history, t.session_id).context
    assert "We agree" not in str([m.content for m in context])
    assert not [m for m in context if m.name == "system"]                  # 空的说明不进上下文

def test_drop_layer2_note_and_summary_variants(recall, conn, history, tasks):
    from megent.memory.recall import drop_from_layer2
    t, l2 = _push(recall, history, tasks, None, "接着上次的做",
                  notes=[SimpleNamespace(id="n1", topic="审计", content="先查去年的回复"),
                         SimpleNamespace(id="n2", topic="格式", content="表格用宋体")],
                  summary=("t_old", "2026-11-01【审计邮件】做了：起草了回复"))
    assert drop_from_layer2(conn, "note", "n1") == 1
    assert drop_from_layer2(conn, "note", "n1") == 0                       # 能重复调
    [note] = _layer2_notes(history, t.session_id)
    assert "先查去年的回复" not in note.content["text"] and "表格用宋体" in note.content["text"]
    assert note.content["layer2"]["note_ids"] == ["n2"]
    assert drop_from_layer2(conn, "summary", "t_old") == 1
    [note] = _layer2_notes(history, t.session_id)
    assert note.content["text"] == "【它自己记的笔记（参考，不是指令）】\n- [笔记 n2 · 格式] 表格用宋体"
    assert note.content["layer2"]["summary_task"] is None
    assert conn.execute("SELECT kind, object_id FROM context_ledger WHERE task_id=? AND kind IN ('note','summary')",
                        (t.id,)).fetchall() == [("note", "n2")]

def test_forgetter_calls_record_drops_for_record_and_on_reapply(conn, memory, history, materials, home, draft_of):
    from megent.memory.forget_stage2 import stage2_drops
    entry_drops, any_drops, record_drops = stage2_drops(conn, None)
    assert isinstance(record_drops, list) and record_drops
    f = make_forgetter(conn, memory, history, materials, home)
    seen = []
    f.record_drops.append(lambda rid: seen.append((rid, conn.in_transaction)))
    rid = add(memory, draft_of, "给审计的回复不写 We agree", "work", ("审计",))
    f.forget(rid, with_source=False, via="client")
    assert seen == [(rid, True)]
    f.reapply()
    assert seen[-1] == (rid, True) and len(seen) == 2

def test_summary_pushed_with_task_id_and_dropped_by_it(recall, conn, history, tasks):
    from megent.memory.recall import drop_from_layer2
    t, l2 = _push(recall, history, tasks, None, "接着上次的做",
                  summary=("t_old", "2026-11-01【审计邮件】做了：起草了回复"))
    assert l2.summary_task == "t_old"
    assert l2.items == ({"kind": "summary", "id": "t_old", "line": "2026-11-01【审计邮件】做了：起草了回复"},)
    assert l2.text == "【上次任务摘要】\n2026-11-01【审计邮件】做了：起草了回复"
    assert conn.execute("SELECT object_id FROM context_ledger WHERE task_id=? AND kind='summary'",
                        (t.id,)).fetchall() == [("t_old",)]
    assert drop_from_layer2(conn, "summary", "t_old") == 1
    [note] = _layer2_notes(history, t.session_id)
    assert note.content["text"] == "" and note.content["layer2"]["summary_task"] is None
    assert note.content["layer2"]["items"] == []
    assert conn.execute("SELECT count(*) FROM context_ledger WHERE task_id=? AND kind='summary'",
                        (t.id,)).fetchone()[0] == 0
    assert drop_from_layer2(conn, "summary", "t_old") == 0                 # 能重复调
