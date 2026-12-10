# tests/control/test_intake.py
import time
import pytest
from megent.control.intake import Intake, InboundMessage, is_stop
from megent.history.store import EntryKind
from megent.tasks.store import TaskState

@pytest.fixture
def env(conn, home, tasks, history):
    stops, wakes = [], []
    async def stop_all(via, request_id=None): stops.append(via)
    return Intake(conn, home, tasks, history, stop_all, lambda: wakes.append(1)), stops, wakes

def msg(eid="om_1", text="帮我读一下", channel="feishu", files=()):
    return InboundMessage(channel, eid, text, time.time(), list(files), None)

async def test_new_message_creates_queued_task_with_user_entry(env, tasks, history):
    intake, stops, wakes = env
    r = await intake.handle(msg())
    t = tasks.get(r.task_id)
    assert t.state is TaskState.QUEUED and t.origin_channel == "feishu" and t.title == "帮我读一下"
    e = history.path_to_root(t.session_id)[0]
    assert e.kind is EntryKind.USER_MESSAGE and e.channel == "feishu" and e.content["text"] == "帮我读一下"
    assert wakes == [1]

async def test_new_message_pushed_once_to_client(conn, home, tasks, history):
    pushed = []
    async def push(m, p): pushed.append((m, p))
    async def stop_all(v, request_id=None): pass
    intake = Intake(conn, home, tasks, history, stop_all, lambda: None, push=push)
    r = await intake.handle(msg(eid="om_7", text="帮我做件事"))
    await intake.handle(msg(eid="om_7", text="帮我做件事"))                    # 同一条又推了一次：不再推给客户端
    items = [p["item"] for m, p in pushed if m == "chat.appended"]
    assert len(items) == 1
    assert items[0]["who"] == "you" and items[0]["text"] == "帮我做件事" and items[0]["task_id"] == r.task_id

async def test_duplicate_inbound_single_task(env, tasks):
    intake, *_ = env
    await intake.handle(msg()); r = await intake.handle(msg())
    assert r.duplicate and len(tasks.active()) == 1

async def test_dedupe_survives_restart(conn, home, tasks, history):
    async def stop_all(v, request_id=None): pass
    await Intake(conn, home, tasks, history, stop_all, lambda: None).handle(msg())
    r = await Intake(conn, home, tasks, history, stop_all, lambda: None).handle(msg())
    assert r.duplicate

async def test_same_id_different_channel_is_not_duplicate(env):
    intake, *_ = env
    await intake.handle(msg(channel="feishu"))
    assert not (await intake.handle(msg(channel="client"))).duplicate

@pytest.mark.parametrize("text", ["停", " 停止 ", "STOP", "stop\n"])
async def test_stop_words(env, tasks, text):
    intake, stops, _ = env
    r = await intake.handle(msg(text=text))
    assert r.stopped and stops == ["feishu"] and tasks.active() == []

async def test_is_seen(env):
    intake, *_ = env
    assert not intake.is_seen("feishu", "om_s1")
    await intake.handle(msg(eid="om_s1"))
    assert intake.is_seen("feishu", "om_s1") and not intake.is_seen("client", "om_s1")

def test_is_stop_requires_whole_message():
    assert not is_stop("停一下这个") and not is_stop("don't stop")

async def test_stop_saved_with_dedupe_even_if_cleanup_never_runs(conn, home, tasks, history):
    import json
    async def crash(via, request_id=None): raise RuntimeError("crash right after commit")
    intake = Intake(conn, home, tasks, history, crash, lambda: None)
    queued = await intake.handle(msg(eid="om_task", text="帮我做件事"))
    with pytest.raises(RuntimeError):
        await intake.handle(msg(eid="om_stop", text="停"))
    assert tasks.get(queued.task_id).state is TaskState.CANCELLED and not tasks.queued()   # 排着的也停了，调度器选不到
    via, ids, finished = conn.execute("SELECT via, task_ids, finished_at FROM stop_requests").fetchone()
    assert via == "feishu" and json.loads(ids) == [queued.task_id] and finished is None             # 清理没做完：重启后补（Task 23）
    async def ok(via, request_id=None): pass
    assert (await Intake(conn, home, tasks, history, ok, lambda: None).handle(msg(eid="om_stop", text="停"))).duplicate

@pytest.mark.parametrize("raw,safe", [
    ("../../outside.txt", "outside.txt"), ("/etc/passwd", "passwd"), ("..\\..\\x.txt", "x.txt"),
    ("..", "file"), ("", "file"), ("a\x00b\n.txt", "ab.txt"), ("合同 v2.pdf", "合同 v2.pdf"),
])
def test_safe_file_name(raw, safe):
    from megent.control.intake import safe_file_name
    assert safe_file_name(raw) == safe

async def test_same_name_attachments_both_kept(env, tmp_path, home, history, tasks):
    intake, *_ = env
    (tmp_path / "a").mkdir(); (tmp_path / "b").mkdir()
    f1 = tmp_path / "a" / "报告.pdf"; f1.write_bytes(b"1")
    f2 = tmp_path / "b" / "报告.pdf"; f2.write_bytes(b"2")
    r = await intake.handle(msg(files=[f1, f2]))
    work = home.task_dirs(r.task_id).work
    assert (work / "报告.pdf").read_bytes() == b"1" and (work / "报告-2.pdf").read_bytes() == b"2"
    assert history.path_to_root(tasks.get(r.task_id).session_id)[0].content["files"] == ["报告.pdf", "报告-2.pdf"]

async def test_message_sent_before_a_processed_stop_is_not_started(env, tasks):
    intake, stops, _ = env
    now = time.time(); ms = int(now * 1000)
    await intake.handle(InboundMessage("feishu", "om_stop", "停", now, [], None, feishu_ms=ms))
    r = await intake.handle(InboundMessage("feishu", "om_a", "做 A", now - 30, [], None, feishu_ms=ms - 30_000))  # 停之前发的，补收时才到
    assert tasks.get(r.task_id).state is TaskState.CANCELLED and not tasks.queued()
    r2 = await intake.handle(InboundMessage("feishu", "om_b", "做 B", now + 5, [], None, feishu_ms=ms + 5_000))   # 停之后发的照常
    assert tasks.get(r2.task_id).state is TaskState.QUEUED

async def test_stop_order_never_uses_the_local_clock(env, tasks):
    """第十七轮审阅：本机的钟和飞书的钟不一样，不能拿来比先后。"""
    from megent.control.stop_record import record_stop
    intake, *_ = env
    record_stop(tasks, "client")                                       # 客户端的"停"：没有飞书时间
    old = time.time() - 3600
    r = await intake.handle(InboundMessage("feishu", "om_old", "做 A", old, [], None, feishu_ms=int(old * 1000)))
    assert tasks.get(r.task_id).state is TaskState.QUEUED              # 不拿本机记下的时间去比飞书消息
    future_ms = int((time.time() + 86400) * 1000)
    await intake.handle(InboundMessage("feishu", "om_stop", "停", time.time(), [], None, feishu_ms=future_ms))
    r2 = await intake.handle(InboundMessage("client", "c1", "做 B", time.time(), [], None))
    assert tasks.get(r2.task_id).state is TaskState.QUEUED             # 客户端的消息不和飞书的"停"比

async def test_menu_stop_that_reaches_us_late_does_not_cancel_newer_messages(env, tasks):
    from megent.control.stop_record import record_stop
    intake, *_ = env
    record_stop(tasks, "feishu", feishu_ms=100_000)                    # Alex 在飞书时间 100.0 秒点了菜单"停"（事件头的时间）
    r = await intake.handle(InboundMessage("feishu", "om_new", "做 C", time.time(), [], None, feishu_ms=100_800))
    assert tasks.get(r.task_id).state is TaskState.QUEUED              # 点完之后发的：照常做，事件晚到本机也不影响
    r2 = await intake.handle(InboundMessage("feishu", "om_same", "做 D", time.time(), [], None, feishu_ms=100_000))
    assert tasks.get(r2.task_id).state is TaskState.QUEUED             # 同一毫秒不算"之前"
    r3 = await intake.handle(InboundMessage("feishu", "om_before", "做 E", time.time(), [], None, feishu_ms=99_000))
    assert tasks.get(r3.task_id).state is TaskState.CANCELLED

async def test_title_truncated_and_single_line(env, tasks):
    intake, *_ = env
    r = await intake.handle(msg(text="第一行\n" + "长" * 60))
    t = tasks.get(r.task_id)
    assert "\n" not in t.title and len(t.title) == 40

async def test_title_redacted_before_truncation(env, tasks):
    intake, *_ = env
    key = "sk-ant-api03-" + "t" * 40
    r = await intake.handle(msg(text="备注" * 12 + "：" + key))   # key 从第 26 个字开始；先截的话只剩 15 个字，认不出来
    assert key[:12] not in tasks.get(r.task_id).title

async def test_files_moved_into_task_workdir(env, tmp_path, home, history, tasks):
    intake, *_ = env
    f = tmp_path / "incoming.pdf"; f.write_bytes(b"%PDF")
    r = await intake.handle(msg(files=[f]))
    assert (home.task_dirs(r.task_id).work / "incoming.pdf").read_bytes() == b"%PDF" and not f.exists()
    e = history.path_to_root(tasks.get(r.task_id).session_id)[0]
    assert e.content["files"] == ["incoming.pdf"]

async def test_attachment_ready_before_task_is_created(env, tmp_path, home, tasks, monkeypatch):
    intake, *_ = env
    f = tmp_path / "a.pdf"; f.write_bytes(b"%PDF")
    seen, real = [], tasks.create
    def checking_create(*a, **kw):
        seen.append((home.tasks_root / kw["task_id"] / "work" / "a.pdf").exists()); return real(*a, **kw)
    monkeypatch.setattr(tasks, "create", checking_create)
    await intake.handle(msg(files=[f]))
    assert seen == [True]

async def test_crash_before_commit_then_redelivery_recovers(env, tmp_path, home, tasks, monkeypatch):
    intake, *_ = env
    f = tmp_path / "a.pdf"; f.write_bytes(b"%PDF")
    real = tasks.create
    def crash(*a, **kw): raise RuntimeError("crash before commit")
    monkeypatch.setattr(tasks, "create", crash)
    with pytest.raises(RuntimeError):
        await intake.handle(msg(files=[f]))
    assert tasks.active() == [] and f.exists()                  # 没有任务；原件还在
    monkeypatch.setattr(tasks, "create", real)
    r = await intake.handle(msg(files=[f]))                       # 同一条消息再来一次（补收或客户端重发）
    assert not r.duplicate and not f.exists()
    assert (home.task_dirs(r.task_id).work / "a.pdf").read_bytes() == b"%PDF"
    assert intake.sweep_orphans() == 1                            # 第一次放的那份被清掉
    assert [d.name for d in home.tasks_root.iterdir()] == [r.task_id]

async def test_duplicate_with_attachment_leaves_no_copy(env, tmp_path, home):
    intake, *_ = env
    f1 = tmp_path / "a.pdf"; f1.write_bytes(b"%PDF")
    r = await intake.handle(msg(files=[f1]))
    f2 = tmp_path / "again.pdf"; f2.write_bytes(b"%PDF")          # 同一条又推了一次，附件又下载了一份
    assert (await intake.handle(msg(files=[f2]))).duplicate
    assert not f2.exists() and [d.name for d in home.tasks_root.iterdir()] == [r.task_id]

async def test_sweep_removes_only_handled_originals(env, home):
    intake, *_ = env
    await intake.handle(msg(eid="om_9"))
    for mid in ("om_9", "om_new"):
        d = home.home / "incoming" / mid; d.mkdir(parents=True); (d / "x.pdf").write_bytes(b"x")
    assert intake.sweep_orphans() == 1
    assert not (home.home / "incoming" / "om_9").exists() and (home.home / "incoming" / "om_new").exists()

async def test_push_failure_still_wakes_scheduler(conn, home, tasks, history):
    """执行时加的（Task 21 Ruling）：推给客户端失败时，任务已经提交，调度器仍要被叫醒。"""
    wakes = []
    async def push(m, p): raise ConnectionError("client gone")
    async def stop_all(v, request_id=None): pass
    intake = Intake(conn, home, tasks, history, stop_all, lambda: wakes.append(1), push=push)
    r = await intake.handle(msg(eid="om_p"))
    assert tasks.get(r.task_id).state is TaskState.QUEUED and wakes == [1]

async def test_failed_original_delete_still_wakes(env, tmp_path, tasks, monkeypatch):
    """终审后加的：任务已提交，删原件失败也要叫醒调度器，不抛出。"""
    intake, _, wakes = env
    f = tmp_path / "a.pdf"; f.write_bytes(b"%PDF")
    from pathlib import Path
    real = Path.unlink
    def bad_unlink(self, missing_ok=False):
        if self == f: raise PermissionError("locked")
        return real(self, missing_ok=missing_ok)
    monkeypatch.setattr(Path, "unlink", bad_unlink)
    r = await intake.handle(msg(files=[f]))
    assert tasks.get(r.task_id).state is TaskState.QUEUED and wakes == [1]

def test_sweep_continues_past_undeletable_dir(env, home, monkeypatch):
    """终审后加的：一个删不掉的目录不能让启动失败，其余照清。"""
    import shutil
    from megent.control import intake as mod
    intake, *_ = env
    for n in ("t_bad", "t_ok"):
        (home.tasks_root / n / "work").mkdir(parents=True)
    real = shutil.rmtree
    def rmtree(p, *a, **kw):
        if p.name == "t_bad": raise PermissionError("busy")
        return real(p, *a, **kw)
    monkeypatch.setattr(mod.shutil, "rmtree", rmtree)
    assert intake.sweep_orphans() == 1
    assert (home.tasks_root / "t_bad").exists() and not (home.tasks_root / "t_ok").exists()


@pytest.fixture
def intake(conn, home, tasks, history):
    async def stop_all(via, request_id=None): pass
    return Intake(conn, home, tasks, history, stop_all, lambda: None)

async def test_task_gets_drawer_from_text(intake, tasks):
    r = await intake.handle(InboundMessage("client", "m1", "【工作】把审计回复改短", 0.0))
    t = tasks.get(r.task_id)
    assert (t.drawer.value, t.drawer_basis) == ("work", "said")

async def test_task_default_noted(intake, tasks):
    r = await intake.handle(InboundMessage("client", "m2", "看看供应商续约", 0.0))
    assert tasks.get(r.task_id).drawer_basis == "default_noted"

async def test_new_tasks_open_memory_group(intake, tasks):
    from megent.control.intake import InboundMessage
    r = await intake.handle(InboundMessage("client", "m9", "查一下周报", 0.0))
    assert tasks.config(r.task_id).open_groups == ["files_and_shell", "memory", "plan", "ask", "deliver", "notes", "install", "jobs", "connectors", "skills"]


# ---- Task 27：路由的话 ----
class _FakeRouter:
    """只认"复制我"的小假路由：run_op、resume_pending 按真的写（读 routed_ops、调自己的 handle、置 done）。"""
    def __init__(self, conn, history, calls):
        self._conn, self._history, self.calls = conn, history, calls
        self.fallback = None
    def classify(self, text, files, reply_to):
        from megent.control.router import Routed
        return Routed("copy_me", {})
    def session_for(self, routed):
        r = self._conn.execute("SELECT id FROM sessions WHERE kind='review'").fetchone()
        return r[0] if r else self._history.new_session("rv_main", kind="review")
    async def handle(self, routed, text, files, channel, entry_id, reply_to, op_id=""):
        self.calls.append(routed.kind)
    async def run_op(self, op_id):
        import json
        from megent.control.router import Routed
        from megent.history.store import EntryKind
        kind, groups, entry_id, channel = self._conn.execute(
            "SELECT kind, groups, entry_id, channel FROM routed_ops WHERE id=?", (op_id,)).fetchone()
        text = self._history.get(entry_id).content["text"]
        await self.handle(Routed(kind, json.loads(groups)), text, [], channel, entry_id, None, op_id=f"op:{op_id}")
        from megent.db import transaction
        with transaction(self._conn):
            self._conn.execute("UPDATE routed_ops SET status='done', done_at='now' WHERE id=?", (op_id,))
    async def resume_pending(self):
        ids = [r[0] for r in self._conn.execute("SELECT id FROM routed_ops WHERE status='pending' ORDER BY id")]
        for i in ids:
            await self.run_op(i)
        return len(ids)


@pytest.fixture
def intake_with_router(conn, home, tasks, history):
    calls = []
    async def stop_all(via, request_id=None): pass
    router = _FakeRouter(conn, history, calls)
    return Intake(conn, home, tasks, history, stop_all, lambda: None, router=router), calls


async def test_routed_message_recorded_once_and_no_task(intake_with_router, tasks, conn):
    intake, calls = intake_with_router
    from megent.control.intake import InboundMessage
    r1 = await intake.handle(InboundMessage("client", "m-r1", "复制我", 0.0))
    r2 = await intake.handle(InboundMessage("client", "m-r1", "复制我", 0.0))
    assert r1.task_id is None and r2.duplicate
    assert calls == ["copy_me"] and conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


async def test_routed_op_saved_with_message_and_resumed_after_crash(intake_with_router, conn):
    intake, calls = intake_with_router
    from megent.control.intake import InboundMessage
    async def boom(op_id):
        raise SystemExit                                   # 提交之后、做之前进程没了
    real = intake._router.run_op
    intake._router.run_op = boom
    with pytest.raises(SystemExit):
        await intake.handle(InboundMessage("client", "m-r2", "复制我", 0.0))
    assert conn.execute("SELECT kind, status FROM routed_ops").fetchall() == [("copy_me", "pending")]
    r = await intake.handle(InboundMessage("client", "m-r2", "复制我", 0.0))      # 重推：被去重挡掉
    assert r.duplicate and calls == []
    intake._router.run_op = real
    assert await intake._router.resume_pending() == 1
    assert calls == ["copy_me"] and conn.execute("SELECT status FROM routed_ops").fetchone()[0] == "done"


async def test_new_task_keeps_its_default_caps_snapshot(env, tasks, settings):
    intake, *_ = env
    defaults = {"cost": 25, "minutes": 15, "tool_calls": 40}
    settings.set("limits.task_default", defaults)
    first = await intake.handle(msg(eid="cap_1"))
    settings.set("limits.task_default", {**defaults, "minutes": 30})
    second = await intake.handle(msg(eid="cap_2"))
    assert tasks.get(first.task_id).caps == defaults
    assert tasks.get(second.task_id).caps == {**defaults, "minutes": 30}
