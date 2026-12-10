# tests/harness/test_summary.py
import json
import logging

import pytest
from megent.harness.summary import TaskSummaries
from megent.history.store import EntryKind as K
from megent.memory.recall import Scope
from megent.tasks.store import TaskState as S
from megent.harness import limits
from tests.fakes import FakeBg

def finished(tasks, history, title, project=None, drawer="work", state=S.DONE, **kw):
    from megent.drawers import Drawer
    t = tasks.create(history.new_session("pending"), title, "client", prompt_version="stage2-1",
                     drawer=Drawer(drawer), project=project, **kw)
    e = history.append(t.session_id, K.USER_MESSAGE, {"text": title}, role="user", channel="client")
    tasks.transition(t.id, S.RUNNING, "s"); tasks.transition(t.id, state, "x")
    return t, e

async def test_writes_one_summary_with_valid_sources(conn, tasks, history):
    t, e = finished(tasks, history, "审计邮件", project="2026 审计")
    bg = FakeBg([{"done": "起草了回复", "stopped_at": "等对方确认", "open_points": "截止日期", "source_entry_ids": [e, 99999]}])
    s = TaskSummaries(conn, tasks, history, bg)
    assert await s.run_once() == 1 and await s.run_once() == 0
    row = conn.execute("SELECT done, source_entry_ids, template_version FROM task_summaries WHERE task_id=?", (t.id,)).fetchone()
    assert row[0] == "起草了回复" and row[1] == f"[{e}]" and row[2] == "task-summary-2"

async def test_summary_for_only_with_project_or_continue_last(conn, tasks, history):
    t, e = finished(tasks, history, "审计邮件", project="2026 审计")
    bg = FakeBg([{"done": "起草了回复", "stopped_at": "等对方确认", "open_points": "无", "source_entry_ids": [e]}])
    s = TaskSummaries(conn, tasks, history, bg)
    await s.run_once()
    assert s.summary_for(Scope("tx", "work", None), "帮我写周报") is None
    assert "起草了回复" in s.summary_for(Scope("tx", "work", "2026 审计"), "看看")[1]
    assert "起草了回复" in s.summary_for(Scope("tx", "work", None), "接着上次的做")[1]
    assert s.summary_for(Scope("tx", "personal", None), "接着上次的做") is None

async def test_forgetting_source_removes_summary_and_it_never_comes_back(conn, tasks, history):
    """生成摘要 → 连同来源一起忘掉 → 再"接着上次"：旧内容不能回来。"""
    t, e = finished(tasks, history, "审计邮件", project="2026 审计")
    bg = FakeBg([{"done": "给王总的回复里写了账号 123", "stopped_at": "等确认", "open_points": "无", "source_entry_ids": [e]}])
    s = TaskSummaries(conn, tasks, history, bg)
    await s.run_once()
    history.delete(e)                                                 # Forgetter 在同一个事务里做这两步
    assert s.drop_for_entries([e]) == 1
    assert s.summary_for(Scope("tx", "work", None), "接着上次的做") is None
    assert await s.run_once() == 0                                   # 会话里没有剩下的记录，不重写

async def test_forget_during_generation_result_discarded(conn, tasks, history):
    """模型正在写摘要时你让它忘掉：写回时发现来源没了，扔掉结果，不写回。"""
    t, e = finished(tasks, history, "审计邮件", project="2026 审计")
    e2 = history.append(t.session_id, K.MODEL_TEXT, {"text": "好的"}, role="assistant")
    s = None
    class ForgetMidway(FakeBg):
        async def complete_json(self, *a, **k):
            history.delete(e); s.drop_for_entries([e])               # 写到一半时忘掉
            return await super().complete_json(*a, **k)
    bg = ForgetMidway([{"done": "旧内容", "stopped_at": "x", "open_points": "x", "source_entry_ids": [e2]},
                       {"done": "新内容", "stopped_at": "x", "open_points": "x", "source_entry_ids": [e2]}])
    s = TaskSummaries(conn, tasks, history, bg)
    assert await s.run_once() == 0
    assert conn.execute("SELECT count(*) FROM task_summaries").fetchone()[0] == 0
    assert await s.run_once() == 1                                    # 下一圈从剩下的记录重写
    assert "旧内容" not in s.summary_for(Scope("tx", "work", "2026 审计"), "看看")[1]
    assert f"#{e} " not in bg.calls[-1]["user"]

async def test_latest_skips_summary_whose_source_was_deleted(conn, tasks, history):
    t, e = finished(tasks, history, "审计邮件", project="2026 审计")
    s = TaskSummaries(conn, tasks, history, FakeBg([{"done": "旧", "stopped_at": "x", "open_points": "x", "source_entry_ids": [e]}]))
    await s.run_once()
    history.delete(e)                                                 # 假设联动漏了
    assert s.latest("work", project="2026 审计") is None

async def test_legacy_tasks_skipped(conn, tasks, history):
    from megent.drawers import Drawer
    t = tasks.create(history.new_session("pending"), "老", "client", prompt_version="stage1-1")
    tasks.transition(t.id, S.RUNNING, "s"); tasks.transition(t.id, S.DONE, "x")
    assert await TaskSummaries(conn, tasks, history, FakeBg([])).run_once() == 0


# ---- 补充：输入格式、作业名、时机、日志、定时任务、联动 ----

def out(done="做了", src=()):
    return {"done": done, "stopped_at": "停在", "open_points": "没定", "source_entry_ids": list(src)}

async def test_prompt_lines_job_name_outcome_and_no_txn_across_await(conn, tasks, history):
    t, e = finished(tasks, history, "审计邮件", state=S.FAILED)
    m = history.append(t.session_id, K.MODEL_TEXT, {"text": "我先查邮件"}, role="assistant")
    call = history.append(t.session_id, K.MODEL_TOOL_CALL, {"name": "MailSearch", "input": "{}"}, role="assistant")
    r = history.append(t.session_id, K.TOOL_RESULT, {"name": "MailSearch", "output": "甲" * 500, "state": "success"},
                       role="tool")
    n = history.append(t.session_id, K.SYSTEM_NOTE, {"text": "收尾提醒"}, role="system")
    l2 = history.append(t.session_id, K.SYSTEM_NOTE, {"text": "【上次任务摘要】\n旧摘要",
                                                       "layer2": {"items": []}}, role="system")
    seen = []
    class Spy(FakeBg):
        async def complete_json(self, *a, **k):
            seen.append(conn.in_transaction)
            return await super().complete_json(*a, **k)
    bg = Spy([out(src=[e, r])])
    assert await TaskSummaries(conn, tasks, history, bg).run_once() == 1
    assert seen == [False]
    call_ = bg.calls[0]
    assert call_["job"] == f"task_summary:{t.id}" and call_["template"] == "task-summary-2"
    user = call_["user"]
    assert "任务：审计邮件" in user and "结果：没做完" in user
    assert f"#{e} 用户：审计邮件" in user and f"#{m} 它：我先查邮件" in user
    cap = limits.SUMMARY_TOOL_RESULT_CHARS
    assert f"#{r} 工具 MailSearch：" + "甲" * cap in user and "甲" * (cap + 1) not in user
    assert f"#{n} 系统：收尾提醒" in user
    assert f"#{call} " not in user and f"#{l2} " not in user and "旧摘要" not in user   # 第 ② 层说明不当材料
    row = conn.execute("SELECT input_entry_ids, source_entry_ids, drawer, project, schedule_id FROM task_summaries "
                       "WHERE task_id=?", (t.id,)).fetchone()
    assert json.loads(row[0]) == [e, m, r, n] and json.loads(row[1]) == [e, r]
    assert row[2:] == ("work", None, None)

async def test_long_input_omits_the_middle_and_records_only_what_was_fed(conn, tasks, history, monkeypatch):
    import megent.harness.summary as summary_mod
    monkeypatch.setattr(summary_mod, "SUMMARY_INPUT_CHARS", 200)
    t, e = finished(tasks, history, "长任务")
    ids = [e] + [history.append(t.session_id, K.MODEL_TEXT, {"text": f"第{i}条" + "字" * 30}, role="assistant")
                 for i in range(20)]
    bg = FakeBg([out(src=[ids[-1]])])
    assert await TaskSummaries(conn, tasks, history, bg).run_once() == 1
    user = bg.calls[0]["user"]
    assert f"#{ids[0]} " in user and f"#{ids[-1]} " in user and f"#{ids[10]} " not in user
    assert "中间省略" in user
    fed = json.loads(conn.execute("SELECT input_entry_ids FROM task_summaries").fetchone()[0])
    assert ids[0] in fed and ids[-1] in fed and ids[10] not in fed
    assert fed == [i for i in ids if f"#{i} " in user]

async def test_cited_ids_kept_only_if_fed_and_huge_ids_do_not_raise(conn, tasks, history, monkeypatch):
    import megent.harness.summary as summary_mod
    monkeypatch.setattr(summary_mod, "SUMMARY_INPUT_CHARS", 200)
    t, e = finished(tasks, history, "长任务")
    ids = [e] + [history.append(t.session_id, K.MODEL_TEXT, {"text": f"第{i}条" + "字" * 30}, role="assistant")
                 for i in range(20)]
    call = history.append(t.session_id, K.MODEL_TOOL_CALL, {"name": "MailSearch", "input": "{}"}, role="assistant")
    bg = FakeBg([out(src=[e, 10**20, ids[10], call])])
    assert await TaskSummaries(conn, tasks, history, bg).run_once() == 1
    assert f"#{ids[10]} " not in bg.calls[0]["user"]                   # 中间省略了，模型没看到
    assert json.loads(conn.execute("SELECT source_entry_ids FROM task_summaries").fetchone()[0]) == [e]

async def test_order_by_end_time_and_only_finished_harness2(conn, tasks, history):
    from megent.drawers import Drawer
    a, _ = finished(tasks, history, "先建后结束")
    running = tasks.create(history.new_session("pending"), "还在做", "client", prompt_version="stage2-1",
                           drawer=Drawer.WORK)
    history.append(running.session_id, K.USER_MESSAGE, {"text": "x"}, role="user", channel="client")
    tasks.transition(running.id, S.RUNNING, "s")
    b = tasks.create(history.new_session("pending"), "后建先结束", "client", prompt_version="stage2-1",
                     drawer=Drawer.WORK)
    history.append(b.session_id, K.USER_MESSAGE, {"text": "y"}, role="user", channel="client")
    tasks.transition(b.id, S.RUNNING, "s"); tasks.transition(b.id, S.CANCELLED, "x")
    conn.execute("UPDATE task_events SET id=id+1000 WHERE task_id=?", (a.id,))   # 让 a 的结束排在 b 后面
    bg = FakeBg([out(), out()])
    s = TaskSummaries(conn, tasks, history, bg)
    assert await s.run_once() == 1 and await s.run_once() == 1 and await s.run_once() == 0
    assert [c["job"] for c in bg.calls] == [f"task_summary:{b.id}", f"task_summary:{a.id}"]

async def test_model_unavailable_or_bad_output_retries_next_time(conn, tasks, history, caplog):
    from megent.models.background import BadModelOutput
    from megent.models.gateway import ModelUnavailable
    t, e = finished(tasks, history, "审计邮件")
    bg = FakeBg([ModelUnavailable(cause="budget", text_key="task.system_paused.budget", params={}),
                 BadModelOutput("x"), out(done="秘密内容")])
    now = [0.0]
    s = TaskSummaries(conn, tasks, history, bg, clock=lambda: now[0])
    with caplog.at_level(logging.INFO):
        assert await s.run_once() == 0 and await s.run_once() == 0
        now[0] += limits.SUMMARY_RETRY_S + 1
        assert await s.run_once() == 1
    assert "秘密内容" not in caplog.text and "审计邮件" not in caplog.text

async def test_bad_output_backs_off_that_task_and_others_go_first(conn, tasks, history):
    from megent.models.background import BadModelOutput
    now = [0.0]
    a, _ = finished(tasks, history, "甲")
    b, _ = finished(tasks, history, "乙")
    bg = FakeBg([BadModelOutput("x"), out(), out()])
    s = TaskSummaries(conn, tasks, history, bg, clock=lambda: now[0])
    assert await s.run_once() == 0                                    # 甲的输出不合格
    assert await s.run_once() == 1 and await s.run_once() == 0        # 乙先写；甲还在等
    now[0] += limits.SUMMARY_RETRY_S + 1
    assert await s.run_once() == 1                                    # 过了时间甲再试
    assert [c["job"] for c in bg.calls] == [f"task_summary:{a.id}", f"task_summary:{b.id}", f"task_summary:{a.id}"]

async def test_follow_up_summary_filed_under_schedule(conn, tasks, history):
    a, _ = finished(tasks, history, "周报", schedule_id="sch1")
    b, _ = finished(tasks, history, "周报改一下", follows_task=a.id)
    s = TaskSummaries(conn, tasks, history, FakeBg([out(done="A 的旧结论"), out(done="B 改完的结论")]))
    assert await s.run_once() == 1 and await s.run_once() == 1
    got = s.latest("work", schedule_id="sch1")
    assert got["task_id"] == b.id and got["done"] == "B 改完的结论" and got["title"] == "周报改一下"
    assert set(got) == {"task_id", "title", "date", "done", "stopped_at", "open_points"}

async def test_latest_same_second_takes_later_written(conn, tasks, history):
    a, _ = finished(tasks, history, "甲", project="P")
    b, _ = finished(tasks, history, "乙", project="P")
    s = TaskSummaries(conn, tasks, history, FakeBg([out(done="甲做的"), out(done="乙做的")]))
    await s.run_once(); await s.run_once()
    conn.execute("UPDATE task_summaries SET created_at='2026-11-18T00:00:00+00:00'")
    later = conn.execute("SELECT task_id FROM task_summaries ORDER BY rowid DESC LIMIT 1").fetchone()[0]
    assert s.latest("work", project="P")["task_id"] == later

async def test_summary_line_format(conn, tasks, history):
    t, e = finished(tasks, history, "审计邮件", project="P")
    s = TaskSummaries(conn, tasks, history,
                      FakeBg([{"done": "起草了回复", "stopped_at": "等确认", "open_points": "截止日期", "source_entry_ids": [e]}]))
    await s.run_once()
    tid, line = s.summary_for(Scope("tx", "work", "P"), "看看")
    date = s.latest("work", project="P")["date"]
    assert tid == t.id and len(date) == 10
    assert line == f"{date}【审计邮件】做了：起草了回复；停在：等确认；没定的：截止日期"
    assert s.summary_for(Scope("tx", "work", None), "please continue from last time")[0] == t.id

async def test_latest_skip_also_drops_it_from_layer2_note(conn, tasks, history, memory, materials):
    t, e = finished(tasks, history, "审计邮件", project="P")
    s = TaskSummaries(conn, tasks, history, FakeBg([out(done="给王总写了账号 123", src=[e])]))
    await s.run_once()
    note = _push_layer2(conn, memory, materials, history, tasks, s)
    assert "账号 123" in _note_text(conn, note)
    history.delete(e)                                                 # 联动漏了
    assert s.latest("work", project="P") is None
    assert "账号 123" not in _note_text(conn, note)
    assert conn.execute("SELECT count(*) FROM task_summaries").fetchone()[0] == 0

def _push_layer2(conn, memory, materials, history, tasks, s, project="P"):
    """照 runner 的做法：新任务开工时推第 ② 层，记一条 SYSTEM_NOTE；返回它的编号。"""
    from megent.db import transaction
    from megent.drawers import Drawer
    from megent.history.search import HistorySearch
    from megent.memory.recall import Recall
    recall = Recall(conn, memory, HistorySearch(conn), materials, history)
    recall.summary_for = s.summary_for
    nt = tasks.create(history.new_session("pending"), "接着做", "client", prompt_version="stage2-1",
                      drawer=Drawer.WORK, project=project)
    with transaction(conn):
        l2 = recall.layer2(Scope(nt.id, "work", project), "接着上次的做", [])
        return history.append(nt.session_id, K.SYSTEM_NOTE, l2.note_content(), role="system")

def _note_text(conn, entry_id):
    return json.loads(conn.execute("SELECT content FROM entries WHERE id=?", (entry_id,)).fetchone()[0])["text"]

async def test_real_forgetter_drops_summary_and_its_layer2_line(conn, tasks, history, memory, materials, home):
    """记忆来源是任务里的一句话 → 生成摘要 → 推进新任务的第 ② 层 → 连同来源忘掉：摘要行和说明里的那一行都没了。"""
    from megent.memory.asklist import AskList
    from megent.memory.forget import ForgetList, Forgetter
    from megent.memory.forget_stage2 import stage2_drops
    from megent.memory.store import Draft, RecordType, SourceRef, SourceRole
    t, e = finished(tasks, history, "给王总的周报分点列出")
    rec = memory.create("r1", Draft(type=RecordType.PREFERENCE, content="给王总的周报分点列出", drawer="work",
                                    block="speaking", sub_item="speaking.audience",
                                    sources=(SourceRef(kind="entry", role=SourceRole.USER, char_start=0, char_end=6,
                                                       entry_id=e),),
                                    quotes=("给王总的周报",), terms=("周报",))).record_id
    s = TaskSummaries(conn, tasks, history, FakeBg([out(done="周报分了三点发给王总", src=[e])]))
    assert await s.run_once() == 1
    note = _push_layer2(conn, memory, materials, history, tasks, s, project=None)
    assert "周报分了三点发给王总" in _note_text(conn, note)
    f = Forgetter(conn, memory, history, materials, home, ForgetList(home.forget_list_file), AskList(conn))
    f.entry_drops, f.any_drops, f.record_drops = stage2_drops(conn, home)
    f.forget(rec, with_source=True, via="client")
    assert conn.execute("SELECT count(*) FROM task_summaries").fetchone()[0] == 0
    assert "周报分了三点发给王总" not in _note_text(conn, note)
    assert conn.execute("SELECT count(*) FROM context_ledger WHERE kind='summary'").fetchone()[0] == 0
    f.reapply()                                                       # 再做一遍什么都不坏
    assert await s.run_once() == 0                                    # 会话里没剩记录，不重写

def test_stage2_drops_registers_summary_drop_with_conn_only(conn, tasks, history, home):
    from megent.memory.forget_stage2 import stage2_drops
    entry_drops, _, _ = stage2_drops(conn, home)
    t, e = finished(tasks, history, "审计邮件")
    conn.execute("INSERT INTO task_summaries (task_id, drawer, done, stopped_at, open_points, source_entry_ids, "
                 "input_entry_ids, template_version, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                 (t.id, "work", "d", "s", "o", "[]", json.dumps([e]), "task-summary-2", "2026-11-18T00:00:00+00:00"))
    for drop in entry_drops:
        drop([e])
    assert conn.execute("SELECT count(*) FROM task_summaries").fetchone()[0] == 0

async def test_run_forever_writes_and_survives_errors(conn, tasks, history):
    import asyncio
    t, e = finished(tasks, history, "审计邮件")
    bg = FakeBg([RuntimeError("boom"), out()])
    s = TaskSummaries(conn, tasks, history, bg)
    wake = asyncio.Event()
    job = asyncio.create_task(s.run_forever(wake, poll_s=0.01))
    for _ in range(200):
        await asyncio.sleep(0.01)
        if conn.execute("SELECT count(*) FROM task_summaries").fetchone()[0]:
            break
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert conn.execute("SELECT count(*) FROM task_summaries").fetchone()[0] == 1
