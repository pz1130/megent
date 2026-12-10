# tests/harness/test_deliver.py
import json
import os
import pytest
from agentscope.message import ToolResultState
from megent.db import transaction
from megent.harness.ask import AskService
from megent.harness.calls import ToolCallLog
from megent.harness.deliver import DeliverService, Footer, NUDGE_NOTE
from megent.harness.plan import PlanStore
from megent.cards import CardService
from megent.outbox import Notifier, render_text
from megent.tasks.store import TaskState as S

@pytest.fixture
def env(home, conn, tasks, history):
    async def push(m, p): pass
    n = Notifier(conn, lambda: [], push)
    cards = CardService(conn, n, push)
    calls = ToolCallLog(conn)
    ask = AskService(conn, tasks, history, cards, PlanStore(conn), wake=lambda: None)
    d = DeliverService(conn, tasks, history, calls, n, home, ask, Footer(conn), wake=lambda: None)
    t = tasks.create(history.new_session("pending"), "审计邮件", "client", prompt_version="stage2-1")
    tasks.transition(t.id, S.RUNNING, "s")
    lease = tasks.issue_lease(t.id)
    other = tasks.create(history.new_session("pending"), "别的", "client")
    return d, calls, t, lease, tasks.config(t.id), other, home, conn

async def run_tool(d, lease, cfg, args, conn, rid=99):
    out = await d.tool(lease, cfg, args, rid)
    if out.commit:
        with transaction(conn):
            out.commit()
    return out

def last_text(conn, task_id, purpose="delivery"):
    r = conn.execute("SELECT body FROM outgoing WHERE task_id=? AND purpose=? ORDER BY id DESC", (task_id, purpose)).fetchone()
    return render_text(json.loads(r[0]))

async def test_verified_items_must_cite_own_successful_records(env):
    d, calls, t, lease, cfg, other, home, conn = env
    ok = calls.record(t.id, lease.generation, "c1", "Bash", {"command": "pytest"}, "ok", exit_code=0)
    bad = calls.record(t.id, lease.generation, "c2", "Bash", {"command": "x"}, "error", exit_code=1)
    theirs = calls.record(other.id, 1, "c3", "Bash", {}, "ok", exit_code=0)
    started = calls.record(t.id, lease.generation, "c4", "Bash", {"command": "pytest -x"}, "pending")
    running = calls.reserve(t.id, lease.generation, "c5", "Bash", {"command": "make"})   # 还在跑（'running'）
    args = {"verified": [{"text": "测试通过", "records": [ok]},
                         {"text": "脚本跑通", "records": [bad]},
                         {"text": "别人的记录", "records": [theirs]},
                         {"text": "编的", "records": [123456]},
                         {"text": "长测试通过", "records": [started]},
                         {"text": "还在编译", "records": [running]}]}
    await run_tool(d, lease, cfg, args, conn)
    row = conn.execute("SELECT verified, unverified FROM deliveries WHERE task_id=?", (t.id,)).fetchone()
    assert [v["text"] for v in json.loads(row[0])] == ["测试通过"]
    assert [(u["text"], u["why"]) for u in json.loads(row[1])] == [
        ("脚本跑通", "failed_record"), ("别人的记录", "other_task"), ("编的", "no_such_record"),
        ("长测试通过", "unfinished_record"), ("还在编译", "unfinished_record")]
    text = last_text(conn, t.id)
    assert text.index("做完并核实过的") < text.index("做完但没核实的")
    assert "引用的记录对不上" in text

async def test_attachment_outside_workdir_rejected(env):
    d, calls, t, lease, cfg, other, home, conn = env
    work = home.task_dirs(t.id).work
    (work / "报告.docx").write_text("x")
    os.symlink("/etc/hosts", work / "link")
    out = await run_tool(d, lease, cfg, {"unverified": ["初稿"], "files": ["/workspace/报告.docx", "../x", "link"]}, conn)
    assert out.state == ToolResultState.ERROR and "../x" in out.text and "link" in out.text
    assert conn.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 0

def _bad_path(work, kind):
    """造一种不合格的附件，返回交给 Deliver 的路径。"""
    if kind == "nul":
        return "报告\x00.docx"
    if kind == "symlinked_parent":
        outside = work.parent / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("s")
        os.symlink(outside, work / "sub")
        return "sub/secret.txt"
    if kind == "fifo":
        os.mkfifo(work / "pipe")
        return "pipe"
    if kind == "directory":
        (work / "dir").mkdir()
        return "dir"
    if kind == "absolute":
        return "/etc/hosts"
    raise AssertionError(kind)

@pytest.mark.parametrize("kind", ["nul", "symlinked_parent", "fifo", "directory", "absolute"])
async def test_bad_attachment_paths_rejected_without_crash(env, tasks, kind):
    """不合格的附件（含 NUL、父目录是指到外面的链接、FIFO、目录、绝对路径）：照常回"不在工作目录里"，什么都不交，不抛。"""
    d, calls, t, lease, cfg, other, home, conn = env
    work = home.task_dirs(t.id).work
    (work / "报告.docx").write_text("x")
    bad = _bad_path(work, kind)
    out = await run_tool(d, lease, cfg, {"unverified": ["初稿"], "files": ["报告.docx", bad]}, conn)
    assert out.state == ToolResultState.ERROR and out.text.startswith("这些附件不在工作目录里：") and bad in out.text
    assert out.commit is None
    assert conn.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 0
    assert tasks.get(t.id).state is S.RUNNING
    assert not (home.delivered_root / t.id).exists()

async def test_files_sent_and_task_done(env, tasks):
    d, calls, t, lease, cfg, other, home, conn = env
    (home.task_dirs(t.id).work / "报告.docx").write_text("x")
    await run_tool(d, lease, cfg, {"unverified": ["初稿"], "files": ["报告.docx"]}, conn)
    assert tasks.get(t.id).state is S.DONE and tasks.get(t.id).delivered_at
    f = conn.execute("SELECT body FROM outgoing WHERE task_id=? AND kind='file'", (t.id,)).fetchone()
    assert json.loads(f[0])["name"] == "报告.docx"

async def test_queued_attachment_keeps_delivered_content_after_undo(env):
    """交付排队（勿扰、断网）→ 撤回改了、删了工作目录里的文件 → 真发出去的仍是交付那一刻的内容。"""
    d, calls, t, lease, cfg, other, home, conn = env
    work = home.task_dirs(t.id).work
    (work / "报告.docx").write_text("交付版")
    await run_tool(d, lease, cfg, {"unverified": ["初稿"], "files": ["报告.docx"]}, conn)
    body = json.loads(conn.execute("SELECT body FROM outgoing WHERE task_id=? AND kind='file'", (t.id,)).fetchone()[0])
    (work / "报告.docx").write_text("撤回后的旧版")             # 撤回把它改回去了
    stored = body["path"]
    assert not stored.startswith(str(work)) and stored.startswith(str(home.delivered_root))
    assert open(stored, encoding="utf-8").read() == "交付版"
    (work / "报告.docx").unlink()                              # 连文件都没了
    assert open(stored, encoding="utf-8").read() == "交付版"
    f = json.loads(conn.execute("SELECT files FROM deliveries WHERE task_id=?", (t.id,)).fetchone()[0])
    assert f[0]["stored"] == stored and f[0]["path"] == "报告.docx"
    assert oct(os.stat(stored).st_mode & 0o777) == "0o600"

async def test_footer_counts_come_from_records_not_agent(env):
    d, calls, t, lease, cfg, other, home, conn = env
    conn.execute("INSERT INTO summaries (id, kind, ref, items, created_at) VALUES ('s1','noted',?, '[[1,\"m1\"],[2,\"m2\"]]', 'x')", (t.id,))
    await run_tool(d, lease, cfg, {"unverified": ["参考了 99 条记忆"]}, conn)
    text = last_text(conn, t.id)
    assert "这次记下了 2 条" in text and "参考了 0 条记忆、0 条习惯和 0 条经验" in text
    assert "记了" not in text.split("参考了 0 条")[1]              # 没写笔记就不加那一行

async def test_nothing_to_do_is_short_message(env):
    d, calls, t, lease, cfg, other, home, conn = env
    await run_tool(d, lease, cfg, {"nothing_to_do": "上周没有审计相关的邮件"}, conn)
    assert last_text(conn, t.id) == "【审计邮件】\n上周没有审计相关的邮件"
    body = json.loads(conn.execute("SELECT body FROM outgoing WHERE task_id=? AND purpose='delivery'", (t.id,)).fetchone()[0])
    assert body["parts"][0] == {"text_key": "task.prefix", "params": {"title": "审计邮件"}}

async def test_pending_progress_reports_voided_on_delivery(env, tasks):
    d, calls, t, lease, cfg, other, home, conn = env
    n = d._notifier
    n.hold_for = lambda task_id, purpose, now, schedule_id=None: now + 60 if purpose == "progress" else None
    with transaction(conn):
        oid = n.enqueue(t.id, "text", {"text": "进度"}, channels=["feishu"], purpose="progress")
    assert conn.execute("SELECT push_after FROM outgoing WHERE id=?", (oid,)).fetchone()[0] is not None
    await run_tool(d, lease, cfg, {"unverified": ["初稿"]}, conn)
    assert conn.execute("SELECT status, void_reason FROM outbox WHERE task_id=? AND channel='feishu'"
                        " ORDER BY id LIMIT 1", (t.id,)).fetchone() == ("void", "superseded")
    assert conn.execute("SELECT push_after, push_resolved FROM outgoing WHERE id=?", (oid,)).fetchone() == (None, 1)
    seen = []

    async def push(method, params):
        seen.append(params["item"]["id"])

    n.push = push
    await n.announce(oid)
    assert seen == []

async def test_end_without_deliver_nudges_once_then_fails(env, tasks, history):
    d, calls, t, lease, cfg, other, home, conn = env
    assert d.end_hook(lease, cfg, "我做完了") == {"action": "again", "inputs": [], "notes": [NUDGE_NOTE]}
    r = d.end_hook(lease, tasks.config(t.id), "真的做完了")
    assert r == {"action": "exit"} and tasks.get(t.id).state is S.FAILED
    body = conn.execute("SELECT body FROM outgoing WHERE task_id=? ORDER BY id DESC", (t.id,)).fetchone()[0]
    assert '它没有用"交付"交付。它最后说：真的做完了' in render_text(json.loads(body))


# ---- 定稿副本：commit 没成就删掉（经真的工具网关）----

def _gateway(conn, tasks, history, handler):
    from megent.tools.gateway import ToolGateway
    from megent.tools.registry import ToolRegistry
    from megent.tools.service_tools import ServiceTools
    svc = ServiceTools(recall=None)
    svc.register("Deliver", handler)
    return ToolGateway(tasks, history, ToolRegistry(), lambda tid: None, service=svc, calls=ToolCallLog(conn))

@pytest.fixture
def gw_env(home, conn, tasks, history):
    async def push(m, p): pass
    n = Notifier(conn, lambda: [], push)
    ask = AskService(conn, tasks, history, CardService(conn, n, push), PlanStore(conn), wake=lambda: None)
    d = DeliverService(conn, tasks, history, ToolCallLog(conn), n, home, ask, Footer(conn), wake=lambda: None)
    t = tasks.create(history.new_session("pending"), "审计邮件", "client", prompt_version="stage2-1",
                     open_groups=["deliver"])
    tasks.transition(t.id, S.RUNNING, "s")
    (home.task_dirs(t.id).work / "报告.docx").write_text("交付版")
    return d, t, tasks.issue_lease(t.id), home, conn

def _copies(home, task_id):
    d = home.delivered_root / task_id
    return sorted(p.name for p in d.iterdir()) if d.exists() else []

ARGS_WITH_FILE = {"unverified": ["初稿"], "files": ["报告.docx"]}

async def test_stale_deliver_removes_copies(gw_env, tasks, history):
    from megent.tasks.store import StaleLease
    d, t, lease, home, conn = gw_env
    made = []
    async def stale(lease, cfg, args, record_id):
        out = await d.tool(lease, cfg, args, record_id)
        made.extend(_copies(home, t.id))
        tasks.invalidate(lease.task_id)                        # 复制完、提交前被"停"了
        return out
    gw = _gateway(conn, tasks, history, stale)
    with pytest.raises(StaleLease):
        await gw.invoke(lease, tasks.config(t.id), "r1", "Deliver", "c1", ARGS_WITH_FILE)
    assert made == ["1-报告.docx"] and _copies(home, t.id) == []
    assert conn.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 0
    assert tasks.get(t.id).state is S.RUNNING

async def test_cancel_after_handler_removes_copies(gw_env, tasks, history, monkeypatch):
    """处理器已经复制完，网关在第二次拍快照时被取消（关服务）：副本删掉，什么都不记。"""
    import asyncio, threading
    import megent.tools.gateway as gwmod
    d, t, lease, home, conn = gw_env
    real, n, entered, release = gwmod._snapshot_task, [0], threading.Event(), threading.Event()
    def slow(task_id):
        n[0] += 1
        if n[0] == 2:
            entered.set(); release.wait(5)
        return real(task_id)
    monkeypatch.setattr(gwmod, "_snapshot_task", slow)
    gw = _gateway(conn, tasks, history, d.tool)
    job = asyncio.ensure_future(gw.invoke(lease, tasks.config(t.id), "r1", "Deliver", "c1", ARGS_WITH_FILE))
    while not entered.is_set():
        await asyncio.sleep(0.01)
    assert _copies(home, t.id) == ["1-报告.docx"]
    job.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert _copies(home, t.id) == []
    assert conn.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 0

async def test_cancel_during_copy_removes_copies(gw_env, tasks, history, monkeypatch):
    """复制还在线程里跑时被取消：等复制做完再删掉，不留半份。"""
    import asyncio, threading
    import megent.harness.deliver as dmod
    d, t, lease, home, conn = gw_env
    real, entered, release, finished = dmod._copy_all, threading.Event(), threading.Event(), threading.Event()
    def slow(dest, items):
        entered.set(); release.wait(5)
        try:
            return real(dest, items)
        finally:
            finished.set()
    monkeypatch.setattr(dmod, "_copy_all", slow)
    gw = _gateway(conn, tasks, history, d.tool)
    job = asyncio.ensure_future(gw.invoke(lease, tasks.config(t.id), "r1", "Deliver", "c1", ARGS_WITH_FILE))
    while not entered.is_set():
        await asyncio.sleep(0.01)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    release.set()
    while not finished.is_set():
        await asyncio.sleep(0.01)
    for _ in range(20):                                        # 完成回调在事件循环里跑
        await asyncio.sleep(0.01)
    assert _copies(home, t.id) == []
    assert conn.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 0

async def test_delivered_through_gateway_keeps_copy(gw_env, tasks, history):
    d, t, lease, home, conn = gw_env
    gw = _gateway(conn, tasks, history, d.tool)
    chunk = await gw.invoke(lease, tasks.config(t.id), "r1", "Deliver", "c1", ARGS_WITH_FILE)
    assert "已交付。" in chunk.content[0].text and tasks.get(t.id).state is S.DONE
    assert _copies(home, t.id) == ["1-报告.docx"]
    assert oct((home.delivered_root / t.id).stat().st_mode & 0o777) == "0o700"

def test_copy_refuses_fifo_without_blocking(tmp_path):
    """检查之后源文件被换成 FIFO（没有写的一方）：复制线程不能卡死，直接报错、不留临时文件。"""
    import threading
    from megent.harness.deliver import _copy_one
    os.mkfifo(tmp_path / "pipe")
    final = tmp_path / "out" / "1-pipe"
    final.parent.mkdir()
    result = {}
    def run():
        try:
            _copy_one(str(tmp_path / "pipe"), final)
            result["v"] = "copied"
        except OSError as e:
            result["v"] = e
    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(2)
    assert not th.is_alive(), "copy blocked on a FIFO"
    assert isinstance(result["v"], OSError)
    assert list(final.parent.iterdir()) == []


async def test_nudge_is_fixed_for_all_task_sets(env, tasks, history, settings):
    from megent.prompts import CURRENT_TASK_PROMPT, builtin
    from megent.prompts.book import PromptBook, install
    d, calls, t, lease, cfg, other, home, conn = env
    book = PromptBook(conn, settings)
    install(book)
    try:
        book.save("task.how_like_user.shared", {"text": "- 自定义规则。"}, CURRENT_TASK_PROMPT)
        t2 = tasks.create(history.new_session("p"), "定制规则", "client", prompt_version=book.latest_set())
        tasks.transition(t2.id, S.RUNNING, "s")
        l2 = tasks.issue_lease(t2.id)
        assert d.end_hook(l2, tasks.config(t2.id), "我做完了") == {
            "action": "again", "inputs": [], "notes": [builtin.NOTE_NUDGE]}
        assert d.end_hook(lease, cfg, "我做完了") == {
            "action": "again", "inputs": [], "notes": [builtin.NOTE_NUDGE]}
    finally:
        install(None)

async def test_blocker_stops_delivery(env):
    d, calls, t, lease, cfg, other, home, conn = env
    d.blockers.append(lambda tid: "还有电脑操作的卡在等 Alex 批，批完或作废之后再交付。")
    out = await d.tool(lease, cfg, {"unverified": ["好了"]}, 1)
    assert out.state.name == "ERROR" and "电脑操作" in out.text


def test_presses_line(env):
    from megent.computer.tools import presses_line_for
    from megent.outbox import render_text
    d, calls, t, lease, cfg, other, home, conn = env
    d._footer.extra.append(presses_line_for(conn))
    conn.execute(
        "INSERT INTO computer_presses (task_id, app, label, action, via, at) "
        "VALUES (?, 'Chrome', '提交', 'click', 'approved', 'x')",
        (t.id,),
    )
    lines = d._footer.lines(t.id)
    assert any("Chrome「提交」（经你同意）" in render_text(line) for line in lines)

