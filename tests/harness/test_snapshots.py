# tests/harness/test_snapshots.py
import os
import pytest
from megent.harness.snapshots import FileSnapshots
from megent.history.store import EntryKind
from megent.outbox import render_text

@pytest.fixture
def snap(conn, home):
    return FileSnapshots(conn, home)

def work(home, tid="t1"):
    return home.task_dirs(tid).work

def test_undo_restores_start_and_is_itself_undoable(snap, home):
    w = work(home)
    (w / "原件.docx").write_text("v0")
    snap.take("t1", "start")
    (w / "原件.docx").write_text("v1"); (w / "新.txt").write_text("n")
    snap.take("t1", "before_tool")
    assert snap.can_undo("t1")
    assert snap.undo("t1")
    assert (w / "原件.docx").read_text() == "v0" and not (w / "新.txt").exists()
    assert snap.redo("t1")
    assert (w / "原件.docx").read_text() == "v1" and (w / "新.txt").read_text() == "n"

def test_drop_task_deletes_its_blobs_now_but_keeps_shared_ones(snap, home):
    (work(home, "t1") / "a.txt").write_text("只在 t1")
    (work(home, "t1") / "s.txt").write_text("两边都有")
    (work(home, "t2") / "s.txt").write_text("两边都有")
    snap.take("t1", "start"); snap.take("t2", "start")
    blobs = lambda: sorted(p.name for p in (home.file_snapshots_root / "blobs").rglob("*") if p.is_file())
    assert len(blobs()) == 2
    snap.drop_task("t1")
    assert len(blobs()) == 1 and not snap.has_start("t1") and snap.has_start("t2")

def test_can_undo_after_single_write_in_real_call_order(snap, home):
    """真实顺序：开始拍一份 → 工具执行前拍（和开始一样，不记）→ 工具改了文件 → 直接交付，之后再没拍过。"""
    w = work(home)
    (w / "表.xlsx").write_text("v0")
    snap.take("t1", "start")
    assert snap.take("t1", "before_tool") is None
    (w / "表.xlsx").write_text("v1")
    assert snap.can_undo("t1")
    assert snap.undo("t1") and (w / "表.xlsx").read_text() == "v0"
    assert not snap.can_undo("t1")

def test_unchanged_dir_adds_no_manifest_and_dedups_blobs(snap, home, conn):
    w = work(home)
    (w / "a").write_text("same"); (w / "b").write_text("same")
    assert snap.take("t1", "start") is not None
    assert snap.take("t1", "before_tool") is None
    blobs = list((home.file_snapshots_root / "blobs").rglob("*"))
    assert len([b for b in blobs if b.is_file()]) == 1

def test_prune_keeps_recent_and_removes_orphans(snap, home, conn):
    w = work(home)
    (w / "a").write_text("old")
    snap.take("t1", "start")
    conn.execute("UPDATE file_snapshots SET created_at='2000-01-01T00:00:00Z'")
    assert snap.prune() == 1
    assert not [b for b in (home.file_snapshots_root / "blobs").rglob("*") if b.is_file()]

def test_symlinks_and_internal_dir_ignored(snap, home):
    w = work(home)
    (w / ".megent").mkdir(); (w / ".megent" / "x").write_text("i")
    os.symlink("/etc/hosts", w / "l")
    snap.take("t1", "start")
    m = snap._latest("t1")
    assert m == {}

async def test_first_run_takes_start_snapshot(harness2_inbox, home):
    from agentscope.message import TextBlock
    h = harness2_inbox
    h.runner._snapshots = h.snapshots
    task = await h.submit("改一下表格")
    (home.task_dirs(task.id).work / "表.xlsx").write_text("v0")
    h.model.script = [("ok", [TextBlock(text="x")])] * 3
    await h.runner.run_one(task)
    assert h.snapshots.has_start(task.id)
    assert "表.xlsx" in h.snapshots._first(task.id, "start")

async def test_crash_after_run_record_before_snapshot_retakes_start(harness2_inbox, home):
    """写了运行记录、还没拍开始前的快照就崩溃：重启后这次运行补拍，不会再也撤不回开始前。"""
    from agentscope.message import TextBlock
    h = harness2_inbox
    h.runner._snapshots = h.snapshots
    task = await h.submit("改一下表格")
    (home.task_dirs(task.id).work / "表.xlsx").write_text("v0")
    h.tasks.start_run(task.id, h.tasks.issue_lease(task.id).generation, "work")
    h.tasks.close_open_runs("crashed", True)                                  # 重启时收尾
    assert not h.snapshots.has_start(task.id)
    h.model.script = [("ok", [TextBlock(text="x")])] * 3
    await h.runner.run_one(h.tasks.get(task.id))
    assert h.snapshots.has_start(task.id)

async def test_undo_right_after_pause_waits_for_run_to_finish(harness2_inbox, home):
    """写文件的命令还没结束，你就暂停并撤回：先不动，等这次运行真正收尾以后再撤回。"""
    from megent.tasks.store import TaskState as S
    h = harness2_inbox
    task = await h.submit("改一下表格")
    w = home.task_dirs(task.id).work
    (w / "表.xlsx").write_text("v0")
    h.snapshots.take(task.id, "start")
    h.tasks.transition(task.id, S.RUNNING, "start")
    run_id = h.tasks.start_run(task.id, h.tasks.issue_lease(task.id).generation, "work")
    (w / "表.xlsx").write_text("v1")                                        # 命令还在写
    assert h.tasks.pause(task.id, "user", "user") is True
    await h.say("撤回改一下表格的改动")
    assert (w / "表.xlsx").read_text() == "v1"
    assert "还没停下来" in render_text([i for i in h.outgoing if i.get("body")][-1]["body"])
    h.tasks.end_run(run_id, "paused")                                        # 这次运行收尾了
    await h.say("撤回改一下表格的改动")
    assert (w / "表.xlsx").read_text() == "v0"

async def test_scheduler_skips_task_being_restored(tasks, history, settings):
    from megent.harness.scheduler import LaneScheduler
    a = tasks.create(history.new_session("pending"), "a", "client")
    restoring = {a.id}
    sched = LaneScheduler(tasks, settings, lambda t, lane: None, held=restoring.__contains__)
    assert sched.pick() is None
    restoring.clear()
    assert sched.pick()[0].id == a.id

async def test_undo_command(harness2_inbox, home):
    h = harness2_inbox
    task = await h.submit("改一下表格")
    w = home.task_dirs(task.id).work
    (w / "表.xlsx").write_text("v0")
    h.snapshots.take(task.id, "start")
    (w / "表.xlsx").write_text("v1")
    h.tasks.transition(task.id, __import__("megent.tasks.store", fromlist=["TaskState"]).TaskState.CANCELLED, "x")
    await h.say("撤回改一下表格的改动")
    assert (w / "表.xlsx").read_text() == "v0"


# ---- 补充：本任务自己加的几处 ----

def _last_text(h):
    return render_text([i for i in h.outgoing if i.get("body")][-1]["body"])

async def test_undo_running_task_refused_and_redo_command(harness2_inbox, home):
    from megent.tasks.store import TaskState as S
    h = harness2_inbox
    task = await h.submit("改一下表格")
    w = home.task_dirs(task.id).work
    (w / "表.xlsx").write_text("v0")
    h.snapshots.take(task.id, "start")
    (w / "表.xlsx").write_text("v1")
    h.tasks.transition(task.id, S.RUNNING, "start")
    await h.say("撤回改一下表格的改动")
    assert (w / "表.xlsx").read_text() == "v1" and "还在做" in _last_text(h)
    h.tasks.transition(task.id, S.CANCELLED, "x")
    await h.say("撤回改一下表格的改动")
    assert (w / "表.xlsx").read_text() == "v0" and "已撤回" in _last_text(h)
    await h.say("撤回改一下表格的改动")                                       # 已经是开始前的样子
    assert "没有可以撤回的改动" in _last_text(h)
    await h.say("恢复撤回前的样子")
    assert (w / "表.xlsx").read_text() == "v1" and "恢复到撤回前" in _last_text(h)

def test_restore_never_writes_through_symlinked_dir(snap, home, tmp_path):
    """agent 把子目录换成指向外面的符号链接：恢复时不跟着链接写到工作目录外面。"""
    w = work(home)
    (w / "sub").mkdir(); (w / "sub" / "f.txt").write_text("v0")
    snap.take("t1", "start")
    outside = tmp_path / "outside"; outside.mkdir()
    (w / "sub" / "f.txt").unlink(); (w / "sub").rmdir()
    os.symlink(outside, w / "sub")
    snap.undo("t1")
    assert not (outside / "f.txt").exists()

def test_restore_removes_emptied_dirs_and_creates_missing(snap, home):
    w = work(home)
    (w / "keep").mkdir(); (w / "keep" / "k.txt").write_text("k")
    snap.take("t1", "start")
    (w / "keep" / "k.txt").unlink(); (w / "keep").rmdir()
    (w / "new" / "deep").mkdir(parents=True); (w / "new" / "deep" / "n.txt").write_text("n")
    assert snap.undo("t1")
    assert (w / "keep" / "k.txt").read_text() == "k" and not (w / "new").exists()

def test_blob_and_dir_modes(snap, home):
    (work(home) / "a").write_text("x")
    snap.take("t1", "start")
    root = home.file_snapshots_root / "blobs"
    blob = next(p for p in root.rglob("*") if p.is_file())
    assert blob.stat().st_mode & 0o777 == 0o600
    assert blob.parent.stat().st_mode & 0o777 == 0o700 and root.stat().st_mode & 0o777 == 0o700

def test_prune_keeps_start_of_unfinished_task(snap, home, conn, new_task):
    t = new_task("还在排队")
    (work(home, t.id) / "a").write_text("v0")
    snap.take(t.id, "start")
    (work(home, t.id) / "a").write_text("v1")
    snap.take(t.id, "before_tool")
    conn.execute("UPDATE file_snapshots SET created_at='2000-01-01T00:00:00Z'")
    assert snap.prune() == 1
    assert snap.has_start(t.id) and snap.undo(t.id)
    assert (work(home, t.id) / "a").read_text() == "v0"

def test_has_open_run(tasks, new_task):
    t = new_task()
    assert not tasks.has_open_run(t.id)
    rid = tasks.start_run(t.id, tasks.issue_lease(t.id).generation, "work")
    assert tasks.has_open_run(t.id)
    tasks.end_run(rid, "done")
    assert not tasks.has_open_run(t.id)

async def test_gateway_snapshots_before_mutating_tool(harness2_inbox, home):
    """改文件的工具执行之前拍一份；只读的工具不拍。"""
    h = harness2_inbox
    gw = h.api.tool_gw
    assert "Bash" in __import__("megent.harness.snapshots", fromlist=["x"]).MUTATING_TOOLS
    calls = []
    class Spy:
        def take(self, task_id, reason, tool_call_id=None):
            calls.append((task_id, reason, tool_call_id))
    gw._snapshots = Spy()
    from megent.tasks.store import TaskState as S
    task = await h.submit("改一下表格")
    h.tasks.transition(task.id, S.RUNNING, "start")
    lease = h.tasks.issue_lease(task.id)
    cfg = h.tasks.config(task.id)
    from tests.fakes import FakeSandbox
    h.runner.sandboxes[task.id] = FakeSandbox()
    await gw.invoke(lease, cfg, "r1", "Read", "c1", {"file_path": "x.txt"})
    assert calls == []
    await gw.invoke(lease, cfg, "r2", "Write", "c2", {"file_path": "x.txt"})
    assert calls and calls[0][0] == task.id and calls[0][1] == "before_tool" and calls[0][2] is not None


# ---- 忘掉的联动 ----

def _task_with_first_message(history, tasks, text="把表格改一下"):
    sid = history.new_session("pending")
    t = tasks.create(sid, "表格", "client")
    eid = history.append(sid, EntryKind.USER_MESSAGE, {"text": text, "files": []}, role="user", channel="client")
    return t, eid

def test_stage2_drops_entry_drop_removes_snapshots_delivered_and_inbox_text(conn, home, history, tasks, snap):
    from megent.memory.forget_stage2 import stage2_drops
    t, eid = _task_with_first_message(history, tasks)
    (work(home, t.id) / "表.xlsx").write_text("机密")
    snap.take(t.id, "start")
    (home.delivered_root / t.id).mkdir(); (home.delivered_root / t.id / "表.xlsx").write_text("机密")
    conn.execute("INSERT INTO task_inbox (task_id, channel, external_id, text, route, status, entry_id, created_at)"
                 " VALUES (?, 'client', 'x1', '插话的原文', 'single', 'read', ?, '2026-01-01')", (t.id, eid))
    entry_drops, any_drops, _ = stage2_drops(conn, home)
    for f in entry_drops:
        f([eid])
    assert not snap.has_start(t.id)
    assert not [p for p in (home.file_snapshots_root / "blobs").rglob("*") if p.is_file()]
    assert not (home.delivered_root / t.id).exists()
    assert conn.execute("SELECT text FROM task_inbox").fetchone()[0] == ""
    for f in entry_drops:                                                      # 能重复调
        f([eid])
    for f in any_drops:
        f()

def test_stage2_drops_ignores_later_messages_of_task(conn, home, history, tasks, snap):
    from megent.memory.forget_stage2 import stage2_drops
    t, _ = _task_with_first_message(history, tasks)
    later = history.append(tasks.get(t.id).session_id, EntryKind.USER_MESSAGE, {"text": "再加一列", "files": []},
                           role="user", channel="client")
    (work(home, t.id) / "表.xlsx").write_text("v0")
    snap.take(t.id, "start")
    entry_drops, _, _ = stage2_drops(conn, home)
    for f in entry_drops:
        f([later])
    assert snap.has_start(t.id)

def test_stage2_drops_built_without_paths(conn):
    from megent.memory.forget_stage2 import stage2_drops
    entry_drops, any_drops, record_drops = stage2_drops(conn, None)
    assert isinstance(entry_drops, list) and isinstance(any_drops, list) and isinstance(record_drops, list)

def test_forgetter_calls_drops_in_apply_and_reapply(conn, home, memory, history, materials, tasks, snap):
    from megent.memory.asklist import AskList
    from megent.memory.forget import ForgetList, Forgetter
    from megent.memory.forget_stage2 import stage2_drops
    from megent.memory.store import Draft, RecordType, SourceRef, SourceRole
    t, eid = _task_with_first_message(history, tasks, "给王总的周报分点列出")
    (work(home, t.id) / "周报.docx").write_text("v0")
    snap.take(t.id, "start")
    f = Forgetter(conn, memory, history, materials, home, ForgetList(home.forget_list_file), AskList(conn))
    assert f.entry_drops == [] and f.any_drops == []
    seen = {"entry": [], "any": 0}
    f.entry_drops, f.any_drops, f.record_drops = stage2_drops(conn, home)
    f.entry_drops.append(lambda ids: seen["entry"].append((list(ids), conn.in_transaction)))
    f.any_drops.append(lambda: seen.__setitem__("any", seen["any"] + 1))
    src = SourceRef(kind="entry", role=SourceRole.USER, char_start=0, char_end=4, entry_id=eid)
    rid = memory.create("r1", Draft(type=RecordType.PREFERENCE, content="周报分点", drawer="work",
                                    block="speaking", sub_item="speaking.audience", sources=(src,),
                                    quotes=("给王总的",), terms=("周报",))).record_id
    f.forget(rid, with_source=True, via="client")
    assert seen["entry"] == [([eid], True)] and seen["any"] == 1
    assert not snap.has_start(t.id)
    # 从备份恢复：快照行回来了，重放忘掉清单时又删掉
    conn.execute("INSERT INTO file_snapshots (task_id, seq, reason, manifest, created_at) "
                 "VALUES (?, 1, 'start', '{}', '2026-01-01')", (t.id,))
    f.reapply()
    assert not snap.has_start(t.id) and seen["any"] == 2


# ---- 审阅修正第 1 轮：存内容失败不能留下残缺清单；扫的时候不跟着换上来的符号链接 ----

import errno

def _blob_texts(home):
    root = home.file_snapshots_root / "blobs"
    return [p.read_bytes() for p in root.rglob("*") if p.is_file()] if root.is_dir() else []

def test_blob_store_unwritable_during_start_records_nothing(snap, home):
    """内容文件存不进去：这一份不记，has_start 还是假，撤回删不了你的原件。"""
    w = work(home)
    (w / "原件.docx").write_text("v0")
    os.chmod(home.file_snapshots_root, 0o500)
    try:
        with pytest.raises(OSError):
            snap.take("t1", "start")
    finally:
        os.chmod(home.file_snapshots_root, 0o700)
    assert not snap.has_start("t1") and snap._latest("t1") == {}
    assert not snap.undo("t1")
    assert (w / "原件.docx").read_text() == "v0"

def test_blob_store_failure_before_undo_aborts_undo(snap, home, monkeypatch):
    """撤回前那一份存不进去：不撤回（不动文件、不记 before_undo），之后也没有可恢复的。"""
    w = work(home)
    (w / "原件.docx").write_text("v0")
    snap.take("t1", "start")
    (w / "原件.docx").write_text("v1"); (w / "新.txt").write_text("n")
    def full(*a, **k):
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(FileSnapshots, "_store", full)
    with pytest.raises(OSError):
        snap.undo("t1")
    assert (w / "原件.docx").read_text() == "v1" and (w / "新.txt").read_text() == "n"
    assert snap.last_undone() is None

def _race(monkeypatch, triggers, swap):
    """lstat（不跟链接的 stat）看到 triggers 里的名字以后，马上调 swap()：模拟容器在 lstat 和 open 之间换掉它。"""
    real_stat, real_lstat = os.stat, os.lstat
    fired = []
    def fire(p):
        if not fired and os.path.basename(os.fsdecode(p)) in triggers:
            fired.append(p); swap()
    def stat(p, *a, dir_fd=None, follow_symlinks=True):
        st = real_stat(p, *a, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        if not follow_symlinks:
            fire(p)
        return st
    def lstat(p, *a, dir_fd=None):
        st = real_lstat(p, *a, dir_fd=dir_fd)
        fire(p)
        return st
    monkeypatch.setattr(os, "stat", stat)
    monkeypatch.setattr(os, "lstat", lstat)
    return fired

def test_file_swapped_for_symlink_after_lstat_is_not_stored(snap, home, tmp_path, monkeypatch):
    w = work(home)
    host = tmp_path / "host_secret.txt"; host.write_text("HOST SECRET")
    (w / "a.txt").write_text("mine")
    def swap():
        (w / "a.txt").unlink(); os.symlink(host, w / "a.txt")
    fired = _race(monkeypatch, {"a.txt"}, swap)
    snap.take("t1", "start")
    monkeypatch.undo()
    assert fired
    assert "a.txt" not in snap._latest("t1")
    assert not any(b"HOST SECRET" in b for b in _blob_texts(home))

@pytest.mark.parametrize("trigger", ["sub", "f.txt"])     # 进子目录之前换；已经列出子目录里的文件以后再换
def test_parent_dir_swapped_for_symlink_is_not_followed(snap, home, tmp_path, monkeypatch, trigger):
    w = work(home)
    hostdir = tmp_path / "hostdir"; hostdir.mkdir(); (hostdir / "f.txt").write_text("HOST SECRET")
    (w / "sub").mkdir(); (w / "sub" / "f.txt").write_text("mine")
    (w / "zz.txt").write_text("z")
    def swap():
        (w / "sub" / "f.txt").unlink(); (w / "sub").rmdir(); os.symlink(hostdir, w / "sub")
    fired = _race(monkeypatch, {trigger}, swap)
    snap.take("t1", "start")
    monkeypatch.undo()
    assert fired
    assert not [k for k in snap._latest("t1") if k.startswith("sub")]
    assert not any(b"HOST SECRET" in b for b in _blob_texts(home))


# ---- 审阅修正第 2 轮：同时打开的目录 fd 只和深度有关，和一层里有多少个子目录无关 ----

def test_wide_tree_does_not_exhaust_fds(snap, home):
    """node_modules 这类一层几百个子目录的工作目录：打开的文件数上限很低时照样拍得成、撤得回。"""
    import resource
    w = work(home)
    for i in range(300):
        (w / f"pkg{i:03d}").mkdir(); (w / f"pkg{i:03d}" / "index.js").write_text(f"v0-{i}")
    deep = w / "deep"
    for i in range(12):
        deep = deep / f"d{i}"
    deep.mkdir(parents=True); (deep / "x.txt").write_text("v0")
    open_now = len(os.listdir("/dev/fd"))
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (open_now + 40, hard))
    try:
        assert snap.take("t1", "start") is not None
        (w / "pkg150" / "index.js").write_text("v1"); (w / "pkg299" / "new.js").write_text("n")
        assert snap.can_undo("t1") and snap.undo("t1")
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    assert len(snap._first("t1", "start")) == 301
    assert (w / "pkg150" / "index.js").read_text() == "v0-150" and not (w / "pkg299" / "new.js").exists()

def test_open_at_closes_fd_when_fstat_fails(home, monkeypatch):
    from megent.harness import snapshots as mod
    w = work(home); (w / "a").write_text("x")
    dfd = os.open(w, os.O_RDONLY | os.O_DIRECTORY)
    opened, closed = [], []
    real_open, real_close = os.open, os.close
    monkeypatch.setattr(os, "open", lambda *a, **k: opened.append(real_open(*a, **k)) or opened[-1])
    monkeypatch.setattr(os, "close", lambda fd: closed.append(fd) or real_close(fd))
    def boom(fd):
        raise OSError(5, "I/O error")
    monkeypatch.setattr(os, "fstat", boom)
    try:
        with pytest.raises(OSError):
            mod._open_at("a", dfd, mod._FILE_FLAGS, os.stat("a", dir_fd=dfd, follow_symlinks=False))
    finally:
        monkeypatch.undo()
        os.close(dfd)
    assert opened and opened[-1] in closed
