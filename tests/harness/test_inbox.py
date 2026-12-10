# tests/harness/test_inbox.py
import json
import pytest
from agentscope.message import TextBlock, ToolCallBlock
from megent.db import transaction
from megent.harness.inbox import Inbox
from megent.harness.resume import Resumer
from megent.history.store import EntryKind as K
from megent.i18n import set_default_lang
from megent.outbox import render_text
from megent.tasks.store import Origin, TaskState as S

@pytest.fixture
def inbox(stack, home):
    ib = Inbox(stack.conn, stack.tasks, stack.history, stack.notifier, home, wake=stack.wakeup.set)
    stack.api.turns.add_step_hook(ib.step_hook)
    stack.api.turns._end_hooks.insert(0, ib.end_hook)
    stack.runner.inbox = ib
    return ib

def add(ib, conn, task_id, text, ext="m1"):
    with transaction(conn):
        return ib.add_in_txn(task_id, "feishu", ext, text, [], 0.0, "reply_to")

async def test_interjection_reaches_model_and_is_recorded_at_read_time(stack, inbox):
    task = await stack.submit("写一封给供应商的邮件")
    def interject():
        if len(stack.model.calls) == 1:
            add(inbox, stack.conn, task.id, "改短一点")
    stack.model.on_call = interject
    stack.model.script = [("ok", [ToolCallBlock(id="c1", name="Read", input='{"file_path": "a"}')]),
                          ("ok", [TextBlock(text="好，改短了")])]
    await stack.runner.run_one(task)
    second = str([m.content for m in stack.model.calls[1]["messages"]])
    assert "改短一点" in second
    kinds = [e.kind for e in stack.history.path_to_root(task.session_id)]
    assert kinds == [K.USER_MESSAGE, K.MODEL_TOOL_CALL, K.TOOL_RESULT, K.USER_MESSAGE, K.MODEL_TEXT]

async def test_interjection_read_exactly_once_across_restart(stack, inbox):
    task = await stack.submit("整理表格")
    stack.tasks.transition(task.id, S.RUNNING, "start")
    lease = stack.tasks.issue_lease(task.id)
    add(inbox, stack.conn, task.id, "顺便按日期排序")
    cfg = stack.tasks.config(task.id)
    first = inbox.step_hook(lease, cfg)                    # 送到了
    assert first.inputs[0]["text"] == "顺便按日期排序"
    await Resumer(stack.conn, stack.tasks, stack.history).continue_interrupted("控制服务重启")   # 还没调模型就"重启"
    stack.model.script = [("ok", [TextBlock(text="排好了")])]
    await stack.runner.run_one(stack.tasks.get(task.id))
    flat = str([m.content for m in stack.model.calls[0]["messages"]])
    assert flat.count("顺便按日期排序") == 1

async def test_unread_at_delivery_becomes_followup(stack, inbox, home):
    task = await stack.submit("写报告")
    stack.conn.execute("UPDATE tasks SET state='done', delivered_at='x' WHERE id=?", (task.id,))
    (home.task_dirs(task.id).work / "报告.docx").write_text("v1")
    stack.conn.execute("INSERT INTO deliveries (task_id, verified, unverified, not_done, files, created_at)"
                       " VALUES (?, '[]', '[{\"text\":\"初稿\",\"why\":null}]', '[]', ?, 'x')",
                       (task.id, json.dumps([{"path": "报告.docx", "fingerprint": "f"}])))
    stack.conn.execute("INSERT INTO task_inbox (task_id, channel, external_id, text, files, route, status, created_at)"
                       " VALUES (?, 'feishu', 'm9', '顺便把附件也改一下', '[]', 'reply_to', 'unread', 'x')", (task.id,))
    new_id = await inbox.on_task_finished(task.id)
    new = stack.tasks.get(new_id)
    assert new.origin is Origin.FOLLOWUP and new.follows_task == task.id and new.state is S.QUEUED
    path = stack.history.path_to_root(new.session_id)
    assert path[0].content["text"] == "顺便把附件也改一下" and path[1].kind is K.SYSTEM_NOTE
    assert "初稿" in path[1].content["text"] and (home.task_dirs(new_id).work / "报告.docx").read_text() == "v1"
    texts = [render_text(i["body"]) for i in stack.outgoing if i.get("body")]
    assert any("你这句在交付之后才到" in x for x in texts)

async def test_followup_carries_attachments_of_unread_interjection(stack, inbox, home):
    """交付时正好收到"按这个表修改"和两个附件：附件跟着话一起到新任务。"""
    task = await stack.submit("写报告")
    stack.conn.execute("UPDATE tasks SET state='done', delivered_at='x' WHERE id=?", (task.id,))
    old = home.task_dirs(task.id).work
    (old / "报告.docx").write_text("我们交付的版本")
    stack.conn.execute("INSERT INTO deliveries (task_id, verified, unverified, not_done, files, created_at)"
                       " VALUES (?, '[]', '[]', '[]', ?, 'x')", (task.id, json.dumps([{"path": "报告.docx", "fingerprint": "f"}])))
    (old / "按这个表.xlsx").write_text("表")
    (old / "报告 (Alex).docx").write_text("Alex 改过的")
    stack.conn.execute("INSERT INTO task_inbox (task_id, channel, external_id, text, files, route, status, created_at)"
                       " VALUES (?, 'feishu', 'm9', '按这个表修改', ?, 'reply_to', 'unread', 'x')",
                       (task.id, json.dumps(["按这个表.xlsx", "报告 (Alex).docx"])))
    new_id = await inbox.on_task_finished(task.id)
    new = home.task_dirs(new_id).work
    assert (new / "按这个表.xlsx").read_text() == "表"
    assert (new / "报告.docx").read_text() == "我们交付的版本" and (new / "报告 (Alex).docx").read_text() == "Alex 改过的"
    first = stack.history.path_to_root(stack.tasks.get(new_id).session_id)[0]
    assert first.content["text"] == "按这个表修改" and sorted(first.content["files"]) == sorted(["按这个表.xlsx", "报告 (Alex).docx"])

async def test_followup_renames_attachment_that_clashes_with_delivered_file(stack, inbox, home):
    task = await stack.submit("写报告")
    stack.conn.execute("UPDATE tasks SET state='done', delivered_at='x' WHERE id=?", (task.id,))
    old = home.task_dirs(task.id).work
    stored = home.delivered_root / task.id / "1-报告.docx"
    stored.parent.mkdir(parents=True, exist_ok=True); stored.write_text("我们交付的版本")
    (old / "报告-2.docx").write_text("Alex 发回来的改过的版本")           # 插话附件和交付的文件重名，落盘时 place_inside 改了名
    stack.conn.execute("INSERT INTO deliveries (task_id, verified, unverified, not_done, files, created_at)"
                       " VALUES (?, '[]', '[]', '[]', ?, 'x')",
                       (task.id, json.dumps([{"path": "报告.docx", "fingerprint": "f", "stored": str(stored)}])))
    stack.conn.execute("INSERT INTO task_inbox (task_id, channel, external_id, text, files, route, status, created_at)"
                       " VALUES (?, 'feishu', 'm9', '我改了一版', ?, 'reply_to', 'unread', 'x')", (task.id, json.dumps(["报告-2.docx"])))
    stack.conn.execute("UPDATE task_inbox SET orig_files=? WHERE external_id='m9'", (json.dumps(["报告.docx"]),))
    new_id = await inbox.on_task_finished(task.id)
    new = home.task_dirs(new_id).work
    assert (new / "报告.docx").read_text() == "我们交付的版本"
    assert (new / "报告 (2).docx").read_text() == "Alex 发回来的改过的版本"
    first = stack.history.path_to_root(stack.tasks.get(new_id).session_id)[0]
    assert first.content["files"] == ["报告 (2).docx"]

async def test_after_stop_is_a_new_message(stack, inbox):
    task = await stack.submit("查资料")
    stack.tasks.transition(task.id, S.CANCELLED, "stop")
    with transaction(stack.conn):
        assert inbox.add_in_txn(task.id, "feishu", "m2", "再加一条", [], 0.0, "reply_to") is None

async def test_unread_dropped_when_cancelled(stack, inbox):
    task = await stack.submit("查资料")
    add(inbox, stack.conn, task.id, "补一句")
    stack.tasks.transition(task.id, S.CANCELLED, "stop")
    assert inbox.on_task_cancelled(task.id) == 1
    assert inbox.unread(task.id) == []

async def test_crash_between_delivery_and_finally_is_swept_once(stack, inbox):
    task = await stack.submit("写报告")
    stack.tasks.transition(task.id, S.RUNNING, "s")
    add(inbox, stack.conn, task.id, "标题改一下")
    # 交付已经提交：任务是 DONE，但 run_one 的 finally 没跑（进程在这里被强行结束）
    stack.conn.execute("UPDATE tasks SET state='done', delivered_at='x' WHERE id=?", (task.id,))
    other = await stack.submit("别的")
    stack.conn.execute("UPDATE tasks SET state='cancelled' WHERE id=?", (other.id,))
    stack.conn.execute("INSERT INTO task_inbox (task_id, channel, external_id, text, files, route, status, created_at)"
                       " VALUES (?, 'feishu', 'm7', '算了', '[]', 'reply_to', 'unread', 'x')", (other.id,))
    made = await inbox.sweep_finished()                       # 重启后补漏
    assert len(made) == 1
    new = stack.tasks.get(made[0])
    assert new.follows_task == task.id and stack.history.path_to_root(new.session_id)[0].content["text"] == "标题改一下"
    assert inbox.unread(task.id) == [] and inbox.unread(other.id) == []
    assert await inbox.sweep_finished() == []                 # 再调一次不会再建
    assert stack.conn.execute("SELECT count(*) FROM tasks WHERE follows_task=?", (task.id,)).fetchone()[0] == 1

async def test_end_hook_with_unread_goes_again(stack, inbox):
    task = await stack.submit("x")
    stack.tasks.transition(task.id, S.RUNNING, "s")
    lease = stack.tasks.issue_lease(task.id)
    add(inbox, stack.conn, task.id, "等一下，还有")
    r = inbox.end_hook(lease, stack.tasks.config(task.id), "做完了")
    assert r["action"] == "again" and r["inputs"][0]["text"] == "等一下，还有"


# ---- 以下是实现时补的：run_one 的收尾、插话脱敏、chat.list ----

async def test_run_one_finally_opens_followup_for_words_left_unread(stack, home):
    """结束钩子没接上（或者刚好错过）时，run_one 的 finally 把没读的话交给接着做的新任务。"""
    ib = Inbox(stack.conn, stack.tasks, stack.history, stack.notifier, home, wake=stack.wakeup.set)
    stack.runner.inbox = ib                                   # 只接 finally，不接两个钩子
    task = await stack.submit("写一封信")
    def interject():
        add(ib, stack.conn, task.id, "落款写 Alex")
    stack.model.on_call = interject
    stack.model.script = [("ok", [TextBlock(text="写好了")])]
    assert await stack.runner.run_one(task) is S.DONE
    made = stack.conn.execute("SELECT id FROM tasks WHERE follows_task=?", (task.id,)).fetchall()
    assert len(made) == 1 and ib.unread(task.id) == []
    new = stack.tasks.get(made[0][0])
    assert new.origin is Origin.FOLLOWUP and new.title == task.title and new.prompt_version == task.prompt_version
    path = stack.history.path_to_root(new.session_id)
    assert path[0].content["text"] == "落款写 Alex" and "写好了" in path[1].content["text"]   # 老任务没有交付：取最后一句回复
    assert stack.wakeup.is_set()

async def test_run_one_finally_drops_words_when_stopped(stack, inbox):
    task = await stack.submit("查资料")
    def stop_midway():
        add(inbox, stack.conn, task.id, "再查一个")
        stack.tasks.invalidate(task.id)
        stack.tasks.transition(task.id, S.CANCELLED, "stop")
    stack.model.on_call = stop_midway
    stack.model.script = [("hang", 5)]
    assert await stack.runner.run_one(task) is S.CANCELLED
    assert inbox.unread(task.id) == []
    assert stack.conn.execute("SELECT status FROM task_inbox WHERE task_id=?", (task.id,)).fetchone()[0] == "dropped"

async def test_inbox_failure_in_finally_does_not_block_finished(stack, home):
    class Broken:
        async def on_task_finished(self, task_id): raise RuntimeError("boom")
        def on_task_cancelled(self, task_id): raise RuntimeError("boom")
    stack.runner.inbox = Broken()
    task = await stack.submit("x")
    stack.model.script = [("ok", [TextBlock(text="好了")])]
    assert await stack.runner.run_one(task) is S.DONE
    assert await stack.runner.wait_finished(task.id, 0.1)
    assert stack.runner._running == {}

async def test_add_in_txn_redacts_and_defaults_orig_files(stack, inbox):
    task = await stack.submit("x")
    secret = "sk-ant-api03-" + "a" * 40
    with transaction(stack.conn):
        iid = inbox.add_in_txn(task.id, "client", "c1", f"key 是 {secret}", ["表-2.xlsx"], 1.0, "page")
    row = inbox.unread(task.id)[0]
    assert row["id"] == iid and secret not in row["text"]
    assert row["files"] == ["表-2.xlsx"] and row["orig_files"] == ["表-2.xlsx"]

async def test_chat_list_shows_unread_words_until_read(stack, inbox, home, conn, settings):
    from megent.cards import CardService
    from megent.control.client_api import ClientApi
    from megent.control.health import HealthView
    from megent.outbox import OutboxStore
    from megent.rpc.server import Principal
    from tests.fakes import FakeKeychain
    from megent.keychain import KnownSecrets
    async def push(m, p): pass
    async def stop_all(via, request_id=None): pass
    async def toggle(ch, what): pass
    health = HealthView(lambda: [], type("M", (), {"health_problem": lambda self: None})(), OutboxStore(conn), lambda: [])
    api = ClientApi(conn, settings, FakeKeychain(), CardService(conn, stack.notifier, push), stack.notifier,
                    stack.intake, stop_all, health, lambda: None, toggle, KnownSecrets(), push=push)
    chat_list = api.handlers()["chat.list"]
    P = Principal(kind="client", pid=1)
    task = await stack.submit("写报告")
    stack.tasks.transition(task.id, S.RUNNING, "s")
    with transaction(stack.conn):
        iid = inbox.add_in_txn(task.id, "client", "c9", "标题改一下", ["a.txt"], 0.0, "page")
    items = await chat_list(P, {"limit": 10})
    assert items[0] == {"who": "you", "id": f"inbox:{iid}", "task_id": task.id, "kind": "user", "body": None,
                        "text": "标题改一下", "card": None, "files": ["a.txt"], "created_at": items[0]["created_at"],
                        "conversation": "general"}      # opened in the main chat, so it lives there
    assert [i["text"] for i in await chat_list(P, {"limit": 10, "before_id": f"inbox:{iid}"})] == ["写报告"]
    inbox.step_hook(stack.tasks.issue_lease(task.id), stack.tasks.config(task.id))     # 读了：只剩对话历史里那一条
    items = await chat_list(P, {"limit": 10})
    assert [(i["text"], isinstance(i["id"], int)) for i in items] == [("标题改一下", True), ("写报告", True)]


async def test_followup_notice_prefix_comes_from_translation_file(stack, inbox, home):
    task = await stack.submit("写报告")
    stack.conn.execute("UPDATE tasks SET state='done', delivered_at='x' WHERE id=?", (task.id,))
    stack.conn.execute("INSERT INTO task_inbox (task_id, channel, external_id, text, files, route, status, created_at)"
                       " VALUES (?, 'feishu', 'm9', 'one more thing', '[]', 'reply_to', 'unread', 'x')", (task.id,))
    new_id = await inbox.on_task_finished(task.id)
    body = json.loads(stack.conn.execute("SELECT body FROM outgoing WHERE task_id=? AND purpose='notice'",
                                         (new_id,)).fetchone()[0])
    assert body["parts"][0] == {"text_key": "task.prefix", "params": {"title": task.title}}
    set_default_lang("en")
    try:
        text = render_text(body)
    finally:
        set_default_lang("zh-Hans")
    assert text.startswith(f"[{task.title}]") and "【" not in text

async def test_followup_survives_missing_attachment_and_note_names_it(stack, inbox, home):
    task = await stack.submit("写报告")
    stack.conn.execute("UPDATE tasks SET state='done', delivered_at='x' WHERE id=?", (task.id,))
    old = home.task_dirs(task.id).work
    (old / "在.xlsx").write_text("表")
    (old / "没了.xlsx").write_text("丢")
    stack.conn.execute("INSERT INTO task_inbox (task_id, channel, external_id, text, files, route, status, created_at)"
                       " VALUES (?, 'feishu', 'm9', '按这两个表改', ?, 'reply_to', 'unread', 'x')",
                       (task.id, json.dumps(["在.xlsx", "没了.xlsx"])))
    (old / "没了.xlsx").unlink()
    new_id = await inbox.on_task_finished(task.id)
    assert new_id is not None
    path = stack.history.path_to_root(stack.tasks.get(new_id).session_id)
    assert path[0].content["files"] == ["在.xlsx"]
    assert "没了.xlsx" in path[1].content["text"] and "在.xlsx" not in path[1].content["text"].split("没能带过来")[1]

async def test_followup_note_unchanged_when_nothing_skipped(stack, inbox, home):
    task = await stack.submit("写报告")
    stack.conn.execute("UPDATE tasks SET state='done', delivered_at='x' WHERE id=?", (task.id,))
    stack.conn.execute("INSERT INTO task_inbox (task_id, channel, external_id, text, files, route, status, created_at)"
                       " VALUES (?, 'feishu', 'm9', '补一句', '[]', 'reply_to', 'unread', 'x')", (task.id,))
    new_id = await inbox.on_task_finished(task.id)
    path = stack.history.path_to_root(stack.tasks.get(new_id).session_id)
    assert "没能带过来" not in path[1].content["text"] and path[1].content["text"].endswith("工作目录：无。")
