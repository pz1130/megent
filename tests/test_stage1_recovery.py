import asyncio
import json
import time

import pytest

from megent.control import service as service_module
from megent.control.intake import Intake, InboundMessage
from megent.control.recovery import Recovery
from megent.control.stop_record import record_stop
from megent.distill.parse import Parsed, parsed_from_json
from megent.exam.holdout import ExamCandidate
from megent.history.store import EntryKind
from megent.i18n import set_default_lang
from megent.materials.store import Segment
from megent.memory.asklist import AskList
from megent.memory.forget import Forgetter, ForgetList
from megent.memory.store import Draft, RecordStatus, SourceRef, SourceRole
from megent.profile import ProfileService
from megent.rpc.protocol import RpcError
from megent.hostrun.scripts.doc_extract import extract
from tests.control.test_router import router
from tests.control.conftest import running_service_factory
from tests.copyme.test_session import cm, ASK, say
from tests.distill.test_draft import dw, paras
from tests.distill.test_pipeline import make
from tests.distill.test_review import msg, rv
from tests.exam.test_run import er, script, SCORE


async def ignore_stop(*args):
    pass

async def test_routed_feedback_does_not_store_raw_credentials(router, home, conn, history, tasks):
    rt, *_ = router
    i = Intake(conn, home, tasks, history, ignore_stop, lambda: None, router=rt)
    key = "sk-ant-api03-" + "z" * 40
    await i.handle(InboundMessage("client", "test", "第3.2条不对，应该是" + key, time.time()))
    group, eid = conn.execute("SELECT groups, entry_id FROM routed_ops").fetchone()
    assert key not in group and key not in history.get(eid).content["text"]
    assert "rest" not in json.loads(group)

async def test_overview_discards_reply_if_record_was_forgotten(dw, conn, home, history, materials, memory, draft_of):
    w, bg, _ = dw
    fact = "Synthetic detail removed during call"
    rid = memory.create("profile-r", draft_of(content=fact)).record_id
    service = ProfileService(conn, memory, w, bg, w._notifier)
    started, proceed = asyncio.Event(), asyncio.Event()
    real = bg.complete
    bg.outputs.append(fact)
    async def blocked(*a, **k):
        started.set()
        await proceed.wait()
        return await real(*a, **k)
    bg.complete = blocked
    t = asyncio.create_task(service.overview("你对我了解多少"))
    await asyncio.wait_for(started.wait(), 1)
    Forgetter(conn, memory, history, materials, home, ForgetList(home.forget_list_file), AskList(conn)).forget(
        rid, with_source=False, via="client")
    proceed.set()
    oid = await t
    body = json.loads(conn.execute("SELECT body FROM outgoing WHERE id=?", (oid,)).fetchone()[0])
    assert body == {"text_key": "profile.changed"}

async def test_profile_export_replay_reuses_outgoing_file(dw, conn):
    writer, bg, _ = dw
    service = ProfileService(conn, writer._memory, writer, bg, writer._notifier)
    first = await service.export(op_ref="op:83")
    assert await service.export(op_ref="op:83") == first
    assert conn.execute("SELECT count(*) FROM drafts WHERE kind='profile'").fetchone() == (1,)

async def test_forget_removes_draft_with_dependency_in_conclusion(dw, conn, memory, draft_of, home, history, materials):
    w, bg, _ = dw
    for i in range(30):
        memory.create(f"r{i}", draft_of(content=f"Coverage {i}", block="projects"))
    fact = "Synthetic last project to forget"
    rid = memory.create("hidden-project", draft_of(content=fact, block="projects")).record_id
    bg.outputs.extend([{"lines": []}, {"conclusion": fact, "record_ids": [rid]}])
    await w.write("draft")
    path = w._last_path
    body = json.loads(conn.execute("SELECT body FROM outgoing WHERE kind='file'").fetchone()[0])
    assert rid in body["record_ids"] and fact in paras(path)
    Forgetter(conn, memory, history, materials, home, ForgetList(home.forget_list_file), AskList(conn)).forget(
        rid, with_source=False, via="client")
    assert not path.exists()
    assert conn.execute("SELECT kind FROM outgoing WHERE id=1").fetchone() == ("text",)

async def test_file_roundtrip_multiline(rv, memory):
    svc, w, _, parsed, _, rid, _, _ = rv
    source = "第一行\n第二行"
    memory.update("add-lines", rid, 1, {"content": source})
    await w.write("draft")
    path = w._last_path
    parsed["v"] = parsed_from_json(extract(str(path), 2_000_000))
    got = await svc.apply_file(path)
    current = memory.current_of(rid)
    assert got[0] == 0 and current.content == source and current.id == rid

async def test_exam_resumes_after_completed_item(er, conn):
    ex, bg, _, _ = er
    script(bg, 2)
    real = bg.complete
    calls = 0
    async def broken(*a, **k):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("temporary")
        return await real(*a, **k)
    bg.complete = broken
    with pytest.raises(RuntimeError):
        await ex.after_first_review()
    old = conn.execute("SELECT run_id, item_id FROM exam_answers").fetchone()
    old_queries = {c["user"] for c in bg.calls if c["template"].startswith("exam_write")}
    bg.complete = real
    bg.outputs.clear()
    script(bg, 3)
    await ex.after_first_review()
    assert conn.execute("SELECT finished_at FROM exam_runs WHERE id=?", (old[0],)).fetchone()[0]
    assert sum(c["user"] in old_queries for c in bg.calls if c["template"].startswith("exam_write")) == 2

async def test_exam_reuses_draft_when_scoring_was_interrupted(er, conn):
    ex, bg, _, _ = er
    bg.outputs.append("first draft")
    real = bg.complete_json

    async def interrupted(*args, **kwargs):
        raise ConnectionError("scoring unavailable")

    bg.complete_json = interrupted
    with pytest.raises(ConnectionError):
        await ex.after_first_review()
    assert conn.execute("SELECT draft, score FROM exam_answers").fetchone() == ("first draft", "{}")
    bg.complete_json = real
    bg.outputs.append(SCORE)
    script(bg, 3)
    await ex.after_first_review()
    writes = [c for c in bg.calls if c["template"].startswith("exam_write")]
    assert len(writes) == 4

async def test_exam_skips_scoring_forgotten_reference(er, conn):
    ex, bg, _, bank = er
    item = bank.items()[0]
    real = bg.complete
    bg.outputs.extend(["discard this draft", "write for the remaining question", SCORE])
    async def revoke(*a, **k):
        if not bg.calls:
            bank.on_material_forgotten(item.material_id)
        return await real(*a, **k)
    bg.complete = revoke
    await ex.run()
    assert all(item.reference not in c["user"] for c in bg.calls if c["template"].startswith("exam_score"))
    assert conn.execute("SELECT 1 FROM exam_answers WHERE item_id=?", (item.id,)).fetchone() is None

async def test_routed_operation_retries_after_connection_error(router, history, conn):
    rt, *_ = router
    attempts = 0
    async def fail_once(*a, **k):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionError()
    rt.handle = fail_once
    sid = rt.session_for(rt.classify("复制我", [], None))
    eid = history.append(sid, EntryKind.USER_MESSAGE, {"text": "复制我"}, role="user")
    conn.execute(
        "INSERT INTO routed_ops(channel,external_id,kind,groups,session_id,entry_id,files,status,created_at) "
        "VALUES ('client','x','copy_me','{}',?,?,'[]','pending','now')", (sid, eid))
    recovery = Recovery([("routed", rt.resume_pending)], retry_s=0.01)
    await asyncio.wait_for(recovery.run_forever(), 1)
    assert recovery.errors() == {}
    assert conn.execute("SELECT status FROM routed_ops").fetchone() == ("done",)
    assert attempts == 2

async def test_copyme_holds_out_email_with_same_message_id(cm, home, add_material):
    c, bank, bg = cm["c"], cm["exam"], cm["bg"]
    material = add_material(text="Exam original", rel_path="original.eml", fp="original")
    bank.hold_out([ExamCandidate(material.material_id, "email", "en", "email:external:en", "work", "original",
                                 "<same@x>", {"subject": "s"}, "Exam original", "2026-11-01")])
    await c.start("client")
    p = home.home / "copy.eml"
    p.write_text("changed bytes")
    cm["parsed"]["v"] = Parsed("eml", {}, [Segment("p1", "email_body", "Exam original")],
                               {"from": "Alex", "message_id": "<same@x>"}, False)
    await c.on_message("【工作】", [p], "client", say(cm, "【工作】"))
    assert not bank.items()
    assert all("Exam original" not in call["user"] for call in bg.calls)

async def test_old_feishu_word_is_cancelled_after_fallback(router, home, conn, history, tasks):
    rt, *_ = router
    async def ordinary_doc(*a): return None
    rt._review.apply_file = ordinary_doc
    i = Intake(conn, home, tasks, history, ignore_stop, lambda: None, router=rt)
    conn.execute("INSERT INTO drafts (id,kind,status,file_path,created_at) "
                 "VALUES ('d_1','profile','closed','x','now')")
    record_stop(tasks, "feishu", feishu_ms=100_000)
    p = home.home / "old.docx"
    p.write_bytes(b"word fixture")
    await i.handle(InboundMessage("feishu", "old-msg", "请查看", 99, [p], feishu_ms=99_000))
    assert conn.execute("SELECT state FROM tasks").fetchall() == [("cancelled",)]

async def test_forget_card_follows_record_successor(rv, router, conn, memory):
    rt, *_ = router
    svc, dw, bg, _, _, old, _, history = rv
    await dw.write("draft")
    eid, text = msg(history, "第1章第1条不对，应该是周报两页以内")
    bg.outputs.append({"action": "replace", "new_content": "周报两页以内", "drawer": None})
    await svc.correct("1.1", "应该是周报两页以内", eid, text, "op:99")
    rt._review = svc
    rt._memory = memory
    current = memory.current_of(old)
    await rt._send_forget_card("1.1", "op:100")
    card = rt._cards.get("c_op100")
    assert card.data["record_id"] == current.id and current.id != old

async def test_forget_removes_old_question_text_and_index(cm, history, home, materials):
    c, bg, al, conn, memory = (cm[k] for k in ("c", "bg", "al", "conn", "mem"))
    sid = history.new_session("synthetic", kind="review")
    fact = "Synthetic coverage label"
    eid = history.append(sid, EntryKind.USER_MESSAGE, {"text": fact}, role="user")
    src = SourceRef(kind="entry", role=SourceRole.USER, entry_id=eid, char_start=0, char_end=len(fact))
    rid = memory.create("source", Draft(type="preference", content=fact, block="working", drawer="work",
                                       status=RecordStatus.ACTIVE, sources=(src,))).record_id
    al.add(block="working", drawer="both", origin="wrong", seed=fact, record_id=rid)
    bg.outputs.append(ASK(f"How about {fact}?"))
    await c.start("client")
    await c.end("user")
    # A skipped historical question is eligible in similarity matching.
    conn.execute("UPDATE questions SET status='skipped'")
    Forgetter(conn, memory, history, materials, home, ForgetList(home.forget_list_file), al).forget(
        rid, with_source=True, via="client")
    assert conn.execute("SELECT text FROM questions").fetchone() == ("",)
    assert c._picker.similar_questions(fact) == []
    assert all(fact not in body for body, in conn.execute("SELECT body FROM outgoing"))

async def test_committed_draft_reused_on_import_resume(make, dw, conn):
    pl, *_ = make({"工作/a.md": "x"})
    writer, _, _ = dw
    run, _ = pl.new_run()
    conn.execute("UPDATE import_runs SET state='drafting' WHERE id=?", (run,))
    await writer.write("draft", run_id=run)
    pl._write_draft = lambda rid: writer.write("draft", run_id=rid)
    await pl.resume()
    await pl.wait_idle()
    assert conn.execute("SELECT count(*) FROM drafts WHERE run_id=? AND status='open'", (run,)).fetchone() == (1,)

async def test_blind_batch_is_persisted_before_notification(er, conn, add_material):
    ex, bg, cards, bank = er
    material = add_material(text="third body", rel_path="z.eml", fp="third")
    bank.hold_out([ExamCandidate(material.material_id, "email", "en", "email:external:en", "work", "third",
                                 "<third@x>", {"subject": "third"}, "third body", "2026-11-01")])
    script(bg, 6)
    real = cards.push
    async def failed(*args): raise ConnectionError()
    cards.push = failed
    with pytest.raises(ConnectionError):
        await ex.after_first_review()
    cards.push = real
    await ex.after_first_review()
    assert conn.execute("SELECT count(*) FROM exam_blind").fetchone() == (3,)

async def test_blind_card_date_renders_in_current_language(er):
    ex, bg, cards, _ = er
    script(bg, 2)
    cid, = await ex.ask_blind(await ex.run(), n=1)
    try:
        set_default_lang("en")
        assert "Oct 1, 2026" in cards.client_view(cid)["prompt"]
        set_default_lang("zh-Hans")
        assert "2026年10月1日" in cards.client_view(cid)["prompt"]
    finally:
        set_default_lang("zh-Hans")

async def test_quarantine_blocks_restored_data_at_client_boundary(running_service_factory, home, monkeypatch):
    from megent.outbox import OutgoingKind

    async def start_without_socket(self):
        pass

    def fail_forget_list(self):
        raise OSError("forget list unavailable")

    monkeypatch.setattr(service_module.RpcServer, "start", start_without_socket)
    monkeypatch.setattr(Forgetter, "reapply", fail_forget_list)
    async with running_service_factory() as service:
        path = home.exports_dir / "old.docx"
        path.write_bytes(b"restored export")
        oid = service.notifier.enqueue(None, OutgoingKind.FILE, {"path": str(path), "name": path.name})
        api = service.client_api
        assert service.settings.get("system.quarantine")
        assert (await api.call("home.get"))["health"]["ok"] is False
        for method, params in (("profile.export", {}), ("file.path", {"outgoing_id": oid}), ("chat.list", {})):
            with pytest.raises(RpcError, match="quarantine"):
                await api.call(method, params)
        assert await api.call("settings.get")
