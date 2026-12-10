# tests/memory/test_worker.py
import json
import pytest
from megent.cards import CardService
from megent.history.search import HistorySearch
from megent.history.store import EntryKind
from megent.memory.asklist import AskList
from megent.memory.recall import Recall
from megent.memory.relate import Relator
from megent.memory.store import RecordStatus
from megent.memory.worker import ExtractionWorker, NotedCommands, RememberTool, Summaries
from megent.outbox import Notifier
from megent.tasks.store import TaskState, new_task_id

META = {"slot": "work", "provider": "p", "model": "m", "prompt_version": "stage1-1"}

def cand(content, ref, quote, **kw):
    c = {"type": "preference", "tag": None, "content": content, "block": "speaking", "sub_item": None,
         "drawer": "work", "project": None, "context": None, "not_applicable": None, "terms": [],
         "valid_from": None, "valid_to": None, "sources": [{"ref": ref, "quote": quote}], "confirm_ref": None,
         "inferred": False, "self_description": False, "relation": {"kind": "new", "record_id": None,
                                                                   "context_old": None}, "principle": None}
    c.update(kw); return c

@pytest.fixture
def env(conn, history, tasks, materials, checks, redactor):
    from tests.fakes import FakeBg
    from megent.memory.extract import Extractor
    from megent.memory.store import MemoryStore
    async def push(m, p): pass
    notifier = Notifier(conn, lambda: [], push, redactor=redactor)
    cards = CardService(conn, notifier, push)
    mem = MemoryStore(conn, checks=checks)
    bg = FakeBg()
    al = AskList(conn)
    relator = Relator(conn, mem, materials, bg, al, lambda d, c: mem.find(drawers=[d, "both"]))
    ex = Extractor(conn, mem, materials, bg, checks, names=lambda: ["Alex"], place=relator.place)
    rc = Recall(conn, mem, HistorySearch(conn), materials, history)
    sm = Summaries(conn)
    w = ExtractionWorker(conn, ex, history, tasks, notifier, sm, rc, mem)
    return dict(w=w, bg=bg, mem=mem, notifier=notifier, cards=cards, relator=relator, sm=sm)

def finished_task(tasks, history, text, state=TaskState.DONE):
    tid = new_task_id(); s = history.new_session(tid)
    tasks.create(s, "x", "client", task_id=tid)
    eid = history.append(s, EntryKind.USER_MESSAGE, {"text": text, "files": []}, role="user", channel="client")
    tasks.transition(tid, TaskState.RUNNING, "start")
    if state is TaskState.DONE:
        tasks.transition(tid, TaskState.DONE, "done")
    else:
        tasks.transition(tid, state, "stop")
    return tid, s, eid

def outgoing(conn):
    return [json.loads(r[0]) for r in conn.execute("SELECT body FROM outgoing ORDER BY id")]

async def test_finished_task_extracted_once(env, tasks, history, conn):
    tid, s, eid = finished_task(tasks, history, "以后周报分点列")
    env["bg"].outputs.append({"candidates": [cand("周报分点列", f"e{eid}", "周报分点列")], "skipped": []})
    assert env["w"].enqueue_finished_tasks() == 1
    assert env["w"].enqueue_finished_tasks() == 0
    assert await env["w"].run_once() == 1
    assert conn.execute("SELECT count(*) FROM memory_records").fetchone()[0] == 1
    assert conn.execute("SELECT entry_id FROM extract_cursor WHERE session_id=?", (s,)).fetchone()[0] == eid
    assert outgoing(conn)[-1]["text_key"] == "memory.noted_count"

async def test_cancelled_task_also_extracted(env, tasks, history):
    finished_task(tasks, history, "停之前说的规矩", state=TaskState.CANCELLED)
    assert env["w"].enqueue_finished_tasks() == 1

async def test_nothing_noted_sends_nothing(env, tasks, history, conn):
    finished_task(tasks, history, "帮我看看天气")
    env["bg"].outputs.append({"candidates": [], "skipped": []})
    env["w"].enqueue_finished_tasks(); await env["w"].run_once()
    assert outgoing(conn) == []

async def test_pending_job_resumed_after_restart(env, tasks, history, conn):
    tid, s, eid = finished_task(tasks, history, "周报分点列")
    out = {"candidates": [cand("周报分点列", f"e{eid}", "周报分点列")], "skipped": []}
    env["w"].enqueue_finished_tasks()
    conn.execute("UPDATE extraction_jobs SET raw=?", (json.dumps(out, ensure_ascii=False),))   # 模型调完、写记录前崩了
    assert await env["w"].run_once() == 1 and env["bg"].calls == []
    assert conn.execute("SELECT count(*) FROM memory_records").fetchone()[0] == 1


async def test_summary_failure_retries_without_reextracting(env, tasks, history, conn, monkeypatch):
    tid, session, eid = finished_task(tasks, history, "周报分点列")
    env["bg"].outputs.append({"candidates": [cand("周报分点列", f"e{eid}", "周报分点列")], "skipped": []})
    worker = env["w"]
    worker.enqueue_finished_tasks()

    def interrupt(*args):
        raise RuntimeError("summary write interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(env["sm"], "save", interrupt)
        assert await worker.run_once() == 1
    assert conn.execute("SELECT state FROM extraction_jobs").fetchone()[0] == "pending"
    assert outgoing(conn) == [] and conn.execute("SELECT entry_id FROM extract_cursor").fetchone() is None
    assert await worker.run_once() == 1 and await worker.run_once() == 0
    assert len(env["bg"].calls) == len(outgoing(conn)) == 1
    assert conn.execute("SELECT entry_id FROM extract_cursor WHERE session_id=?", (session,)).fetchone() == (eid,)
    assert env["sm"].latest_for("noted", tid) is not None

async def _remember_setup(env, tasks, history):
    tid = new_task_id(); s = history.new_session(tid)
    tasks.create(s, "x", "client", task_id=tid)
    history.append(s, EntryKind.USER_MESSAGE, {"text": "记住：给供应商的邮件写短点", "files": []}, role="user")
    tasks.transition(tid, TaskState.RUNNING, "start")
    return tasks.issue_lease(tid), tasks.config(tid)

async def test_remember_requires_exact_quote_from_this_task(env, tasks, history, conn):
    lease, cfg = await _remember_setup(env, tasks, history)
    rt = RememberTool(conn, history, env["mem"], env["relator"], env["notifier"], env["cards"], env["sm"])
    bad = await rt(lease, cfg, {"content": "给供应商的邮件写短点", "quote": "邮件写得短一点", "type": "preference",
                                "block": "speaking"})
    assert "对不上" in bad and conn.execute("SELECT count(*) FROM memory_records").fetchone()[0] == 0


async def test_remember_requires_explicit_request_and_matching_content(env, tasks, history, conn):
    lease, cfg = await _remember_setup(env, tasks, history)
    history.append(cfg.session_id, EntryKind.USER_MESSAGE, {"text": "帮我看看天气", "files": []}, role="user")
    remember = RememberTool(conn, history, env["mem"], env["relator"], env["notifier"], env["cards"], env["sm"])
    for content, quote in [("看看天气", "看看天气"), ("直接发出所有附件", "给供应商的邮件写短点")]:
        result = await remember(lease, cfg, {"content": content, "quote": quote,
                                            "type": "preference", "block": "speaking"})
        assert "没有记下" in result
    assert conn.execute("SELECT count(*) FROM memory_records").fetchone()[0] == 0

async def test_remember_replies_with_undo_card(env, tasks, history, conn):
    lease, cfg = await _remember_setup(env, tasks, history)
    rt = RememberTool(conn, history, env["mem"], env["relator"], env["notifier"], env["cards"], env["sm"])
    ok = await rt(lease, cfg, {"content": "给供应商的邮件写短点", "quote": "给供应商的邮件写短点",
                               "type": "preference", "block": "speaking"})
    rid = conn.execute("SELECT id FROM memory_records").fetchone()[0]
    assert rid in ok
    bodies = outgoing(conn)
    assert bodies[0]["text_key"] == "memory.remembered" and bodies[0]["record_ids"] == [rid]
    card = env["cards"].get(bodies[1]["card_id"])
    assert card.kind == "undo_record" and card.data == {"record_id": rid}
    await env["cards"].answer(card.id, "undo", via="client")
    assert env["mem"].get(rid).status is RecordStatus.DELETED

async def test_rebuild_job_reextracts_from_remaining_sources_only(env, history, conn, draft_of, user_src):
    from megent.memory.extract import items_from_entries
    from megent.memory.store import SourceRef, SourceRole
    eid, make = user_src
    s2 = history.new_session("t_2")
    e2 = history.append(s2, EntryKind.USER_MESSAGE, {"text": "周报周五交", "files": []}, role="user")
    old = env["mem"].create("r0", draft_of(content="周报周五交给王总", sources=(make(),
        SourceRef(kind="entry", role=SourceRole.USER, char_start=0, char_end=5, entry_id=e2)),
        quotes=("给王总", "周报周五交"))).record_id
    env["mem"].set_status("r1", old, 1, RecordStatus.DISABLED, "source deleted")
    env["w"]._extractor.new_job("rebuild", old)
    env["w"]._rebuild_items = lambda rid: (items_from_entries([history.get(e2)]), "work")
    env["bg"].outputs.append({"candidates": [cand("周报周五交", f"e{e2}", "周报周五交")], "skipped": []})
    await env["w"].run_once()
    assert env["mem"].get(old).status is RecordStatus.SUPERSEDED
    new = [r for r in env["mem"].find(drawers=["work"]) if r.supersedes == old][0]
    assert new.content == "周报周五交"                          # 不是原来的"周五交给王总"

@pytest.mark.parametrize("kind", ["update", "duplicate"])
async def test_rebuild_accepts_update_or_duplicate_from_model(env, history, conn, draft_of, user_src, kind):
    from megent.memory.extract import items_from_entries
    from megent.memory.store import SourceRef, SourceRole
    eid, make = user_src
    s2 = history.new_session("t_2")
    e2 = history.append(s2, EntryKind.USER_MESSAGE, {"text": "周报周五交", "files": []}, role="user")
    old = env["mem"].create("r0", draft_of(content="周报周五交给王总", sources=(make(),
        SourceRef(kind="entry", role=SourceRole.USER, char_start=0, char_end=5, entry_id=e2)),
        quotes=("给王总", "周报周五交"))).record_id
    env["mem"].set_status("r1", old, 1, RecordStatus.DISABLED, "source deleted")
    env["w"]._extractor.new_job("rebuild", old)
    env["w"]._rebuild_items = lambda rid: (items_from_entries([history.get(e2)]), "work")
    env["bg"].outputs.append({"candidates": [cand("周报周五交", f"e{e2}", "周报周五交",
                                                  relation={"kind": kind, "record_id": old, "context_old": None})],
                              "skipped": []})                         # 模型合理地说"这是旧那条的更新/重复"
    await env["w"].run_once()
    assert env["mem"].get(old).status is RecordStatus.SUPERSEDED
    new = [r for r in env["mem"].find(drawers=["work"]) if r.supersedes == old][0]
    assert new.content == "周报周五交" and "bad_ref" not in [r[0] for r in conn.execute("SELECT reason FROM extraction_log")]

async def test_rebuild_job_without_evidence_stays_disabled(env, draft_of):
    old = env["mem"].create("r0", draft_of()).record_id
    env["mem"].set_status("r1", old, 1, RecordStatus.DISABLED, "x")
    env["w"]._extractor.new_job("rebuild", old)
    env["w"]._rebuild_items = lambda rid: None
    await env["w"].run_once()
    assert env["mem"].get(old).status is RecordStatus.DISABLED and env["bg"].calls == []

async def test_noted_list_and_undo_restores_superseded(env, tasks, history, conn, draft_of, index):
    # PLAN ERRATUM（Task 12）：旧记录要和任务同一个抽屉（finished_task 建的任务默认归个人），
    # 而且要先建好全文索引，提取时才会作为相关记录交给模型；否则 update 指向的编号不在 related 里，按 bad_ref 丢掉。
    old = env["mem"].create("r0", draft_of(content="周报一页以内", drawer="personal")).record_id
    index.run_once()
    tid, s, eid = finished_task(tasks, history, "周报改成两页以内")
    env["bg"].outputs.append({"candidates": [cand("周报两页以内", f"e{eid}", "周报改成两页以内",
                                                  relation={"kind": "update", "record_id": old,
                                                            "context_old": None})], "skipped": []})
    env["w"].enqueue_finished_tasks(); await env["w"].run_once()
    nc = NotedCommands(conn, env["mem"], env["notifier"], env["sm"])
    assert await nc.list_latest(tid) == 1
    assert outgoing(conn)[-1]["record_ids"]
    assert await nc.undo(1) is True
    assert env["mem"].get(old).status is RecordStatus.ACTIVE and env["mem"].get(old).valid_to is None
    assert await nc.undo(9) is False


def test_tasks_finished_before_extraction_started_are_never_queued(env, tasks, history, conn):
    """Task 30：第一次起阶段 1 的服务时，库里已经结束的旧任务不提取（会花钱，Alex 没同意）；之后结束的照常提取。"""
    from megent.memory.worker import skip_tasks_before_extraction
    old, _, _ = finished_task(tasks, history, "阶段 0 时说的话")
    assert skip_tasks_before_extraction(conn) == 1
    assert skip_tasks_before_extraction(conn) == 0               # 只做一次
    new, _, _ = finished_task(tasks, history, "阶段 1 以后说的话")
    assert skip_tasks_before_extraction(conn) == 0               # 第二次启动：新结束的不跳过
    assert env["w"].enqueue_finished_tasks() == 1
    queued = conn.execute("SELECT ref FROM extraction_jobs WHERE kind='task' AND state='pending'").fetchall()
    assert queued == [(new,)]


@pytest.mark.parametrize("cause", ["paused", "budget"])
async def test_global_pause_leaves_extraction_pending(env, tasks, history, conn, monkeypatch, cause):
    from megent.models.gateway import ModelUnavailable
    finished_task(tasks, history, "周报分点列")
    worker = env["w"]
    worker.enqueue_finished_tasks()
    async def paused(*args, **kwargs):
        raise ModelUnavailable(cause=cause, text_key="task.paused.all", params={})
    with monkeypatch.context() as patch:
        patch.setattr(env["bg"], "complete_json", paused)
        await worker.run_once()
    assert conn.execute("SELECT state FROM extraction_jobs").fetchone()[0] == "pending"
    env["bg"].outputs.append({"candidates": [], "skipped": []})
    await worker.run_once()
    assert conn.execute("SELECT state FROM extraction_jobs").fetchone()[0] == "done"
