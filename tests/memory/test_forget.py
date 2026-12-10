# tests/memory/test_forget.py
import json
import pytest
from megent.history.search import HistorySearch, entry_search_text
from megent.history.store import EntryKind
from megent.memory.asklist import AskList
from megent.memory.forget import ForgetList, Forgetter
from megent.memory.index import IndexWorker
from megent.memory.recall import Recall, Scope
from megent.memory.store import RecordStatus, SourceRef, SourceRole
from megent.materials.store import Segment
from megent.outbox import Notifier

@pytest.fixture
def fx(conn, home, memory, history, materials):
    dropped = []
    f = Forgetter(conn, memory, history, materials, home, ForgetList(home.forget_list_file), AskList(conn),
                  sketch_drop=lambda rid: dropped.append(rid) or 1)
    w = IndexWorker(conn, history_text=lambda e: entry_search_text(history.get(e)),
                    chunk_text=lambda c: (x.text if (x := materials.chunk(c)) else None))
    rc = Recall(conn, memory, HistorySearch(conn), materials, history)
    return f, w, rc, dropped

def test_forgotten_record_not_searchable_or_recalled(fx, memory, draft_of):
    f, w, rc, _ = fx
    rid = memory.create("r1", draft_of(content="周报交给王总")).record_id
    w.run_once()
    f.forget(rid, with_source=False, via="client"); w.run_once()
    assert memory.get(rid).status is RecordStatus.DELETED and memory.get(rid).content == ""
    assert "王总" not in rc.search_memory(Scope(None, "work"), ["周报"])

def test_fts_has_no_residue_after_forget(fx, memory, draft_of, conn):
    f, w, _, _ = fx
    rid = memory.create("r1", draft_of(content="周报交给王总")).record_id
    w.run_once(); f.forget(rid, with_source=False, via="client"); w.run_once()
    assert conn.execute("SELECT count(*) FROM memory_fts WHERE memory_fts MATCH '\"王总\"'").fetchone()[0] == 0


def test_forget_scrubs_echoes_and_asked_text_for_shared_source(fx, memory, draft_of, conn):
    forgetter, _, _, _ = fx
    target = memory.create("a", draft_of(content="target sample")).record_id
    shared = memory.create("b", draft_of(content="shared sample")).record_id
    ask = AskList(conn)
    question = ask.add(block="speaking", drawer="work", origin="disputed", seed="target sample / shared sample",
                       record_id=shared, related_ids=[target])
    ask.set_status(question, "answered")

    async def push(*args):
        pass

    outgoing = Notifier(conn, lambda: [], push).enqueue(None, "text", {"text": "shared sample", "record_ids": [shared]})
    forgetter.forget(target, with_source=True, via="client")
    assert memory.get(shared).status is RecordStatus.DISABLED
    assert "shared sample" not in conn.execute("SELECT body FROM outgoing WHERE id=?", (outgoing,)).fetchone()[0]
    assert (ask.get(question).status, ask.get(question).seed) == ("void", "")

def test_marks_and_list_have_no_content(fx, memory, draft_of, home, conn, user_src):
    f, _, _, _ = fx
    eid, _ = user_src
    rid = memory.create("r1", draft_of()).record_id
    f.forget(rid, with_source=False, via="client")
    assert conn.execute("SELECT kind, entry_id FROM no_relearn").fetchall() == [("entry", eid)]
    line = home.forget_list_file.read_text(encoding="utf-8")
    assert "周报" not in line and json.loads(line)["record_id"] == rid

def test_forget_with_source_deletes_entry_and_material_file(fx, memory, history, materials, add_material, home,
                                                             user_src, draft_of):
    f, _, _, _ = fx
    eid, make = user_src
    (home.import_dir / "工作" / "审计").mkdir(parents=True)
    (home.import_dir / "工作" / "审计" / "回复.docx").write_bytes(b"x")
    r = add_material()
    ch = materials.chunks(r.material_id)[0]
    src = SourceRef(kind="material", role=SourceRole.USER_MATERIAL, char_start=0, char_end=4,
                    material_id=r.material_id, chunk_id=ch.id, chunk_loc=ch.loc, fingerprint="fp1")
    rid = memory.create("r1", draft_of(sources=(make(), src), quotes=("a", "b"))).record_id
    rep = f.forget(rid, with_source=True, via="client")
    assert history.get(eid).deleted and materials.get(r.material_id).status == "deleted"
    assert not (home.import_dir / "工作" / "审计" / "回复.docx").exists()
    assert rep.entries == (eid,) and rep.materials == (r.material_id,)

async def test_reimport_same_material_does_not_relearn(fx, memory, materials, add_material, make_extractor, draft_of):
    f, _, _, _ = fx
    r = add_material(text="审计回复不写 We agree")
    ch = materials.chunks(r.material_id)[0]
    src = SourceRef(kind="material", role=SourceRole.USER_MATERIAL, char_start=0, char_end=13,
                    material_id=r.material_id, chunk_id=ch.id, chunk_loc=ch.loc, fingerprint="fp1")
    rid = memory.create("r1", draft_of(sources=(src,), quotes=("审计回复不写 We agree",))).record_id
    f.forget(rid, with_source=True, via="client")
    again = add_material(text="审计回复不写 We agree")                    # 你把同一份文件又拷进来了
    from megent.memory.extract import items_from_chunks
    items = items_from_chunks(materials.get(again.material_id), materials.chunks(again.material_id))
    from tests.memory.test_extract import cand
    ex, _, _ = make_extractor([{"candidates": [cand("审计回复不写 We agree", [(items[0].ref, "审计回复不写 We agree")],
                                                    block="deciding")], "skipped": []}])
    out = await ex.run(ex.new_job("material", again.material_id), mode="material", items=items, related=[],
                       drawer="work")
    assert [x for _, x in out.rejected] == ["no_relearn"]

async def test_forget_deletes_exported_file(fx, memory, draft_of, conn, redactor, home):
    f, _, _, _ = fx
    rid = memory.create("r1", draft_of()).record_id
    doc = home.exports_dir / "about-you.docx"; doc.write_bytes(b"x")
    async def push(m, p): pass
    oid = Notifier(conn, lambda: [], push, redactor=redactor).enqueue(
        None, "file", {"name": "关于你.docx", "path": str(doc), "record_ids": [rid]})
    f.forget(rid, with_source=False, via="client")
    assert not doc.exists()
    assert conn.execute("SELECT kind FROM outgoing WHERE id=?", (oid,)).fetchone()[0] == "text"

async def test_forget_scrubs_outgoing_echo_and_sketch_line(fx, memory, draft_of, conn, redactor):
    f, _, _, dropped = fx
    rid = memory.create("r1", draft_of(content="周报交给王总")).record_id
    async def push(m, p): pass
    n = Notifier(conn, lambda: ["feishu"], push, redactor=redactor)
    oid = n.enqueue(None, "text", {"text_key": "memory.remembered", "params": {"content": "周报交给王总", "drawer": "银行"},
                                   "record_ids": [rid]})
    f.forget(rid, with_source=False, via="client")
    body = json.loads(conn.execute("SELECT body FROM outgoing WHERE id=?", (oid,)).fetchone()[0])
    assert body == {"text_key": "memory.scrubbed", "params": {}}
    assert conn.execute("SELECT status, void_reason FROM outbox WHERE outgoing_id=?", (oid,)).fetchone() == \
        ("void", "forgotten")
    assert dropped == [rid]

def test_mixed_sources_disabled_then_rebuilt(fx, memory, history, draft_of, user_src, conn):
    f, _, _, _ = fx
    eid, make = user_src
    s2 = history.new_session("t_2")
    e2 = history.append(s2, EntryKind.USER_MESSAGE, {"text": "周报分点", "files": []}, role="user")
    other = SourceRef(kind="entry", role=SourceRole.USER, char_start=0, char_end=4, entry_id=e2)
    a = memory.create("r1", draft_of(content="A")).record_id                                   # 只用 eid
    b = memory.create("r2", draft_of(content="B", sources=(make(), other), quotes=("x", "周报分点"))).record_id
    f.forget(a, with_source=True, via="client")                                                 # 删了 eid 这条消息
    rec = memory.get(b)
    assert rec.status is RecordStatus.DISABLED and len(rec.sources) == 1 and rec.quotes == ("周报分点",)
    items, drawer = f.rebuild_items(b)
    assert [i.text for i in items] == ["周报分点"] and drawer == "work"          # 只剩下 e2 那一条
    assert conn.execute("SELECT kind, ref FROM extraction_jobs").fetchall() == [("rebuild", b)]

def test_deleting_the_confirmation_disables_records_built_on_it(fx, memory, history, draft_of):
    f, _, _, _ = fx
    s = history.new_session("t_c")
    agent = history.append(s, EntryKind.MODEL_TEXT, {"text": "建议周报分点列", "slot": "work", "provider": "p",
                                                    "model": "m", "prompt_version": "x"}, role="assistant",
                           as_msg_id="r", as_block_id="0")
    ok = history.append(s, EntryKind.USER_MESSAGE, {"text": "好，就分点列", "files": []}, role="user")
    a = memory.create("r1", draft_of(content="好", sources=(SourceRef(kind="entry", role=SourceRole.USER,
                                     char_start=0, char_end=1, entry_id=ok),), quotes=("好",))).record_id
    b = memory.create("r2", draft_of(content="周报分点列", sources=(SourceRef(
        kind="entry", role=SourceRole.AGENT_CONFIRMED, char_start=0, char_end=7, entry_id=agent,
        confirm_entry_id=ok),), quotes=("建议周报分点列",))).record_id
    assert memory.citing_entry(ok) == [a, b]
    f.forget(a, with_source=True, via="client")                       # 连同那句"好"一起删
    assert memory.get(b).status is RecordStatus.DISABLED

def test_rebuild_items_none_when_nothing_left(fx, memory, draft_of):
    f, _, _, _ = fx
    rid = memory.create("r1", draft_of()).record_id
    f.forget(rid, with_source=True, via="client")
    b = memory.create("r2", draft_of(content="B")).record_id                # 来源就是已经删掉的那条消息
    assert f.rebuild_items(b) is None

async def test_pending_forget_survives_crash(fx, memory, draft_of, conn, redactor):
    f, _, _, _ = fx
    from megent.db import transaction
    from megent.outbox import Notifier
    rid = memory.create("r1", draft_of()).record_id
    with transaction(conn):
        f.request(rid, with_source=False, via="client", n="2")
    # 这里崩了：作答已经提交，忘掉还没做。重启后：
    async def push(m, p): pass
    n = Notifier(conn, lambda: [], push, redactor=redactor)
    assert await f.run_pending(n) == 1 and await f.run_pending(n) == 0
    assert memory.get(rid).status is RecordStatus.DELETED
    body = json.loads(conn.execute("SELECT body FROM outgoing ORDER BY id DESC").fetchone()[0])
    assert body == {"text_key": "memory.forgot", "params": {"n": "2"}}

def test_reapply_is_idempotent(fx, memory, draft_of, conn):
    f, _, _, _ = fx
    rid = memory.create("r1", draft_of()).record_id
    f.forget(rid, with_source=False, via="client")
    assert f.reapply() == 0
    conn.execute("DELETE FROM no_relearn")
    assert f.reapply() == 1 and conn.execute("SELECT count(*) FROM no_relearn").fetchone()[0] == 1

def _forget_material_record(fx, memory, materials, add_material, draft_of, with_source):
    f, _, _, _ = fx
    r = add_material(text="审计回复不写 We agree。另附说明。")
    ch = materials.chunks(r.material_id)[0]
    src = SourceRef(kind="material", role=SourceRole.USER_MATERIAL, char_start=0, char_end=16,
                    material_id=r.material_id, chunk_id=ch.id, chunk_loc=ch.loc, fingerprint="fp1")
    rid = memory.create("r1", draft_of(sources=(src,), quotes=("审计回复不写 We agree。",))).record_id
    f.forget(rid, with_source=with_source, via="client")
    return r

@pytest.mark.parametrize("with_source", [True, False])
async def test_new_version_after_forget_still_blocked(fx, memory, materials, add_material, draft_of, make_extractor,
                                                      with_source):
    _forget_material_record(fx, memory, materials, add_material, draft_of, with_source)
    v2 = add_material(segments=[Segment("p1", "body", "另附说明。", "user"),          # 只改了排版、挪了段落：指纹变了
                                Segment("p2", "body", "审计回复不写\nWe agree。", "user")], fp="fp1b")
    assert not v2.paused
    from megent.memory.extract import items_from_chunks
    from tests.memory.test_extract import cand
    items = items_from_chunks(materials.get(v2.material_id), materials.chunks(v2.material_id))
    ex, _, _ = make_extractor([{"candidates": [cand("审计回复不写 We agree", [(items[1].ref, "We agree")],
                                                    block="deciding")], "skipped": []}])
    out = await ex.run(ex.new_job("material", v2.material_id), mode="material", items=items, related=[],
                       drawer="work")
    assert [x for _, x in out.rejected] == ["no_relearn"]

def test_reworded_new_version_is_paused(fx, memory, materials, add_material, draft_of):
    _forget_material_record(fx, memory, materials, add_material, draft_of, True)
    v2 = add_material(text="回复审计时别说同意。另附说明。", fp="fp1c")
    assert v2.paused and materials.get(v2.material_id).status == "paused"

def test_forget_bumps_epoch_and_tells_exam(conn, home, memory, history, materials, draft_of):
    told = []
    f = Forgetter(conn, memory, history, materials, home, ForgetList(home.forget_list_file), AskList(conn),
                  exam_drop_record=told.append)
    rid = memory.create("r1", draft_of()).record_id
    f.forget(rid, with_source=False, via="client")
    assert told == [rid] and conn.execute("SELECT n FROM forget_epoch").fetchone()[0] == 1

def test_switches_block_future_learning(fx, conn, checks, draft_of, materials, add_material):
    f, _, _, _ = fx
    from megent.memory.store import MemoryStore, WriteRejected
    r = add_material()
    f.stop_learning_folder("工作/审计/")
    src = SourceRef(kind="material", role=SourceRole.USER_MATERIAL, char_start=0, char_end=2,
                    material_id=r.material_id, chunk_id=1, chunk_loc="p1", fingerprint="other")
    with pytest.raises(WriteRejected):
        MemoryStore(conn, checks=checks).create("x", draft_of(sources=(src,), quotes=("审计",)))
