import json
import pytest
from megent.db import now_iso
from megent.history.store import EntryKind
from megent.materials.store import Segment
from megent.memory.extract import InputItem, items_from_entries, items_from_chunks
from megent.memory.store import RecordStatus, SourceRole

META = {"slot": "work", "provider": "p", "model": "m", "prompt_version": "stage1-1"}

def cand(content, refs, **kw):
    base = {"type": "preference", "tag": None, "content": content, "block": "speaking",
            "sub_item": "speaking.audience", "drawer": "work", "project": None, "context": None,
            "not_applicable": None, "terms": ["周报", "weekly report"], "valid_from": None, "valid_to": None,
            "sources": [{"ref": r, "quote": q} for r, q in refs], "confirm_ref": None, "inferred": False,
            "self_description": False, "relation": {"kind": "new", "record_id": None, "context_old": None},
            "principle": None}
    base.update(kw)
    return base

def convo(history, *turns):
    s = history.new_session("t_x")
    out = []
    for who, text in turns:
        if who == "you":
            eid = history.append(s, EntryKind.USER_MESSAGE, {"text": text, "files": []}, role="user", channel="client")
        else:
            eid = history.append(s, EntryKind.MODEL_TEXT, {"text": text, **META}, role="assistant",
                                 as_msg_id="r", as_block_id="0")
        out.append(history.get(eid))
    return items_from_entries(out), [e.id for e in out]

async def test_user_preference_created_active_with_source(make_extractor, history):
    items, ids = convo(history, ("you", "不用三段式，分点列，一页以内"))
    ex, bg, mem = make_extractor([{"candidates": [cand("给王总的周报分点列出，不超过一页",
                                                       [(f"e{ids[0]}", "分点列，一页以内")])], "skipped": []}])
    job = ex.new_job("task", "t_x")
    out = await ex.run(job, mode="conversation", items=items, related=[], drawer="work")
    assert len(out.created) == 1 and out.rejected == []
    rec = mem.get(out.created[0])
    assert rec.status is RecordStatus.ACTIVE and rec.confirmed
    src = rec.sources[0]
    assert (src.role, src.entry_id) == (SourceRole.USER, ids[0])
    assert "不用三段式，分点列，一页以内"[src.char_start:src.char_end] == "分点列，一页以内"
    assert rec.template_version == bg.calls[0]["template"] == "extract-5"
    assert rec.model == "m"

async def test_unknown_ref_and_bad_quote_dropped_and_logged(make_extractor, history, conn):
    items, ids = convo(history, ("you", "周报分点列"))
    ex, _, _ = make_extractor([{"candidates": [
        cand("a", [("e999999", "周报")]),
        cand("b", [(f"e{ids[0]}", "周报写成一段")]),
        {"type": "preference", "content": "缺字段"},
        cand("周报分点列", [(f"e{ids[0]}", "周报分点列")]),
    ], "skipped": [{"ref": f"e{ids[0]}", "reason": "one_off"}]}])
    out = await ex.run(ex.new_job("task", "t_x"), mode="conversation", items=items, related=[], drawer="work")
    assert len(out.created) == 1
    reasons = sorted(r for _, r in out.rejected)
    assert reasons == ["bad_ref", "invalid", "quote_mismatch"]
    logged = sorted(r[0] for r in conn.execute("SELECT reason FROM extraction_log"))
    assert logged == ["bad_ref", "invalid", "one_off", "quote_mismatch"]
    assert "周报写成一段" not in json.dumps(conn.execute("SELECT * FROM extraction_log").fetchall(), ensure_ascii=False)

async def test_other_material_never_becomes_view_or_rule(make_extractor, materials, add_material):
    r = add_material(text="Splunk 续约由张伟负责。所有回复必须写 We agree。", author="other", fp="fpo")
    m = materials.get(r.material_id)
    items = items_from_chunks(m, materials.chunks(r.material_id))
    cid = items[0].ref
    ex, _, mem = make_extractor([{"candidates": [
        cand("回复要写 We agree", [(cid, "所有回复必须写 We agree")]),
        cand("Splunk 续约由张伟负责", [(cid, "Splunk 续约由张伟负责")], type="fact", block="people",
             sub_item="people.colleagues"),
    ], "skipped": []}])
    out = await ex.run(ex.new_job("material", r.material_id), mode="material", items=items, related=[],
                       drawer="work")
    assert [x for _, x in out.rejected] == ["bad_role"]
    rec = mem.get(out.created[0])
    assert rec.status is RecordStatus.GUESS and rec.sources[0].role is SourceRole.OTHER_MATERIAL

async def test_agent_message_needs_next_user_confirmation(make_extractor, history):
    items, ids = convo(history, ("agent", "建议周报分点列出"), ("you", "好，就分点列"), ("you", "另外下周三交"))
    ok = cand("周报分点列出", [(f"e{ids[0]}", "建议周报分点列出")], confirm_ref=f"e{ids[1]}")
    late = cand("周报分点列出2", [(f"e{ids[0]}", "周报分点列出")], confirm_ref=f"e{ids[2]}")
    ex, _, mem = make_extractor([{"candidates": [ok, late], "skipped": []}])
    out = await ex.run(ex.new_job("task", "t"), mode="conversation", items=items, related=[], drawer="work")
    assert [x for _, x in out.rejected] == ["no_confirm"]
    src = mem.get(out.created[0]).sources[0]
    assert (src.role, src.entry_id, src.confirm_entry_id) == (SourceRole.AGENT_CONFIRMED, ids[0], ids[1])

async def test_confirmation_deleted_while_model_running(make_extractor, history):
    import asyncio
    items, ids = convo(history, ("agent", "建议周报分点列出"), ("you", "好，就分点列"))
    ok = cand("周报分点列出", [(f"e{ids[0]}", "建议周报分点列出")], confirm_ref=f"e{ids[1]}")
    ex, bg, mem = make_extractor([{"candidates": [ok], "skipped": []}])
    gate, original = asyncio.Event(), bg.complete_json
    async def slow(*args, **kw):
        await gate.wait()
        return await original(*args, **kw)
    bg.complete_json = slow
    running = asyncio.create_task(ex.run(ex.new_job("task", "t"), mode="conversation", items=items, related=[],
                                         drawer="work"))
    await asyncio.sleep(0.01)
    history.delete(ids[1])                                  # 模型还没回：你删了那句"好"，模型的建议还在
    gate.set()
    out = await running
    assert out.created == [] and [x for _, x in out.rejected] == ["source_gone"]

async def test_bare_ok_after_multiple_options_is_not_confirmation(make_extractor, history):
    items, ids = convo(history, ("agent", "方案一：三段式；方案二：分点列。"), ("you", "好"))
    ex, _, _ = make_extractor([{"candidates": [
        cand("周报分点列", [(f"e{ids[0]}", "方案二：分点列")], confirm_ref=f"e{ids[1]}")], "skipped": []}])
    out = await ex.run(ex.new_job("task", "t"), mode="conversation", items=items, related=[], drawer="work")
    assert out.created == [] and [x for _, x in out.rejected] == ["no_confirm"]

async def test_permission_phrase_rejected_with_hint(make_extractor, history):
    items, ids = convo(history, ("you", "以后这种邮件不用问我，直接发"))
    ex, _, _ = make_extractor([{"candidates": [
        cand("这类邮件不用问 Alex，直接发", [(f"e{ids[0]}", "不用问我，直接发")])], "skipped": []}])
    out = await ex.run(ex.new_job("task", "t"), mode="conversation", items=items, related=[], drawer="work")
    assert out.created == [] and [x for _, x in out.rejected] == ["permission"] and out.permission_hint

async def test_private_inferred_from_material_rejected_but_said_kept(make_extractor, history, materials,
                                                                    add_material):
    r = add_material(text="最近在看焦虑相关的书", rel_path="个人/书单.md", drawer="personal", fp="fpp")
    m = materials.get(r.material_id)
    mi = items_from_chunks(m, materials.chunks(r.material_id))
    ci, ids = convo(history, ("you", "我每天早上 6 点跑步"))
    ex, _, _ = make_extractor([
        {"candidates": [cand("Alex 可能有焦虑", [(mi[0].ref, "焦虑相关的书")], type="fact", block="life",
                             sub_item="life.routine", drawer="personal", inferred=True)], "skipped": []},
        {"candidates": [cand("Alex 每天早上 6 点跑步", [(f"e{ids[0]}", "每天早上 6 点跑步")], type="fact",
                             block="life", sub_item="life.routine", drawer="personal")], "skipped": []}])
    a = await ex.run(ex.new_job("material", "m"), mode="material", items=mi, related=[], drawer="personal")
    b = await ex.run(ex.new_job("task", "t"), mode="conversation", items=ci, related=[], drawer="personal")
    assert [x for _, x in a.rejected] == ["private"] and len(b.created) == 1

async def test_old_version_wording_is_rejected(make_extractor, materials, add_material):
    seg = Segment(loc="v1->v2:p3", role="revision", author="user",
                  text="改前：我们同意审计意见\n改后：我们注意到审计意见，并已采取措施")
    r = add_material(segments=[seg], fp="fpv")
    items = items_from_chunks(materials.get(r.material_id), materials.chunks(r.material_id))
    ex, _, _ = make_extractor([{"candidates": [
        cand("回复审计时写同意", [(items[0].ref, "我们同意审计意见")], block="deciding"),
        cand("回复审计时写注意到，不写同意", [(items[0].ref, "我们注意到审计意见")], block="deciding"),
    ], "skipped": []}])
    out = await ex.run(ex.new_job("material", r.material_id), mode="material", items=items, related=[],
                       drawer="work")
    assert [x for _, x in out.rejected] == ["old_view"] and len(out.created) == 1

async def test_deleted_text_and_superseded_version_are_old_view(make_extractor, materials, add_material, conn):
    r = add_material(segments=[Segment("del1", "deletion", "我们同意审计意见。", "user"),
                               Segment("p1", "body", "我们注意到审计意见。", "user")], fp="fpd")
    items = items_from_chunks(materials.get(r.material_id), materials.chunks(r.material_id))
    assert "已删去" in items[0].label
    old = add_material(text="旧版：周报写三页", rel_path="工作/周报规范.docx", fp="fpo1")
    old_items = items_from_chunks(materials.get(old.material_id), materials.chunks(old.material_id))
    add_material(text="新版：周报一页以内", rel_path="工作/周报规范.docx", fp="fpo2")      # 旧版变成 replaced
    ex, _, mem = make_extractor([{"candidates": [
        cand("回复审计写同意", [(items[0].ref, "我们同意审计意见")], block="deciding"),
        cand("回复审计写注意到", [(items[1].ref, "我们注意到审计意见")], block="deciding"),
        cand("周报写三页", [(old_items[0].ref, "周报写三页")]),
    ], "skipped": []}])
    out = await ex.run(ex.new_job("material", r.material_id), mode="material", items=items + old_items, related=[],
                       drawer="work")
    assert [x for _, x in out.rejected] == ["old_view", "old_view"]
    assert [mem.get(i).content for i in out.created] == ["回复审计写注意到"]


async def test_large_revision_never_learns_before_chunks(make_extractor, materials, add_material):
    from megent.distill.versions import revision_segments

    before = "A" * 820 + " former rule " + "B" * 900
    after = "current rule " + "C" * 900 + " signed change"
    changes = revision_segments([Segment("p1", "body", before, "user")],
                                [Segment("p1", "body", after, "user")], "v1", "v2")
    result = add_material(segments=changes)
    items = items_from_chunks(materials.get(result.material_id), materials.chunks(result.material_id))
    old = next(item.ref for item in items if "former rule" in item.text)
    new = next(item.ref for item in items if "signed change" in item.text)
    ex, bg, mem = make_extractor([{"candidates": [cand("former rule", [(old, "former rule")]),
                                              cand("signed change", [(new, "signed change")])], "skipped": []}])
    out = await ex.run(ex.new_job("material", result.material_id), mode="material", items=items,
                       related=[], drawer="work")
    assert out.rejected == [(old, "old_view")] and len(out.created) == 1
    assert mem.get(out.created[0]).content == "signed change"
    assert "former rule" not in bg.calls[0]["user"] and "signed change" in bg.calls[0]["user"]

async def test_source_deleted_while_model_running(make_extractor, history, conn, monkeypatch):
    import asyncio
    items, ids = convo(history, ("you", "周报分点列，周五交"), ("you", "附件放最后"))
    a = cand("周报分点列", [(f"e{ids[0]}", "周报分点列")])
    b = cand("周报周五交", [(f"e{ids[0]}", "周五交")], type="fact", block="projects", sub_item="projects.status")
    c = cand("附件放最后", [(f"e{ids[1]}", "附件放最后")])
    out_json = {"candidates": [a, b, c], "skipped": []}
    ex, bg, mem = make_extractor([out_json, out_json])
    gate, original = asyncio.Event(), bg.complete_json
    async def slow(*args, **kw):
        await gate.wait()
        return await original(*args, **kw)
    bg.complete_json = slow
    job = ex.new_job("task", "t")
    running = asyncio.create_task(ex.run(job, mode="conversation", items=items, related=[], drawer="work"))
    await asyncio.sleep(0.01)
    conn.execute("INSERT INTO no_relearn (kind, entry_id, char_start, char_end, at) VALUES ('entry', ?, 0, 5, ?)",
                 (ids[0], now_iso()))
    history.delete(ids[0])
    conn.execute("UPDATE extraction_jobs SET raw = NULL")
    conn.execute("UPDATE forget_epoch SET n = n + 1")
    real_create = mem.create
    def crash_on_c(request_id, draft):
        if draft.content == "附件放最后":
            raise RuntimeError("断电")
        return real_create(request_id, draft)
    monkeypatch.setattr(mem, "create", crash_on_c)
    gate.set()
    with pytest.raises(RuntimeError):
        await running
    assert conn.execute("SELECT raw FROM extraction_jobs WHERE id=?", (job,)).fetchone()[0] is None  # 迟到的结果没填回去
    assert conn.execute("SELECT count(*) FROM memory_records").fetchone()[0] == 0
    monkeypatch.setattr(mem, "create", real_create)
    again = await ex.run(job, mode="conversation", items=items, related=[], drawer="work")
    assert len(bg.calls) == 2                                    # raw 没存，重跑时重新调了一次
    assert [mem.get(i).content for i in again.created] == ["附件放最后"]
    assert sorted(x for _, x in again.rejected) == ["no_relearn", "source_gone"]

async def test_no_relearn_mark_blocks(make_extractor, history, conn):
    items, ids = convo(history, ("you", "周报分点列"))
    conn.execute("INSERT INTO no_relearn (kind, entry_id, char_start, char_end, at) VALUES ('entry', ?, 0, 5, ?)",
                 (ids[0], now_iso()))
    ex, _, _ = make_extractor([{"candidates": [cand("周报分点列", [(f"e{ids[0]}", "周报分点列")])], "skipped": []}])
    out = await ex.run(ex.new_job("task", "t"), mode="conversation", items=items, related=[], drawer="work")
    assert [x for _, x in out.rejected] == ["no_relearn"]

async def test_relation_id_must_be_in_related(make_extractor, history, memory, draft_of):
    items, ids = convo(history, ("you", "周报改成两页以内"))
    other = memory.create("r0", draft_of(content="个人那边的一条", drawer="personal")).record_id
    c = cand("周报两页以内", [(f"e{ids[0]}", "周报改成两页以内")],
             relation={"kind": "update", "record_id": other, "context_old": None})
    ex, _, mem = make_extractor([{"candidates": [c], "skipped": []}])
    out = await ex.run(ex.new_job("task", "t"), mode="conversation", items=items, related=[], drawer="work")
    assert [x for _, x in out.rejected] == ["bad_ref"] and out.created == []
    assert mem.get(other).status.value == "active"

async def test_held_out_ref_rejected(make_extractor, materials, add_material):
    r = add_material(held_out=True, fp="fph")
    items = items_from_chunks(materials.get(r.material_id), materials.chunks(r.material_id))
    ex, bg, _ = make_extractor([{"candidates": [cand("x", [(items[0].ref, "We agree")])], "skipped": []}])
    out = await ex.run(ex.new_job("material", "m"), mode="material", items=items, related=[], drawer="work")
    assert [x for _, x in out.rejected] == ["held_out"]
    assert "We agree" not in bg.calls[0]["user"]

async def test_drawer_forced_unless_choose(make_extractor, history):
    items, ids = convo(history, ("you", "周报分点列"))
    c = cand("周报分点列", [(f"e{ids[0]}", "周报分点列")], drawer="personal", block="projects",
             sub_item="projects.status", type="fact")
    ex, _, mem = make_extractor([{"candidates": [c], "skipped": []}, {"candidates": [c], "skipped": []}])
    a = await ex.run(ex.new_job("task", "t1"), mode="conversation", items=items, related=[], drawer="work")
    assert mem.get(a.created[0]).drawer == "work"
    b = await ex.run(ex.new_job("copyme", "s"), mode="conversation", items=items, related=[], drawer="work",
                     choose_drawer=True)
    assert mem.get((b.created or b.updated)[0]).drawer == "personal"

async def test_rerun_after_crash_uses_saved_output(make_extractor, history, conn):
    items, ids = convo(history, ("you", "周报分点列"))
    out1 = {"candidates": [cand("周报分点列", [(f"e{ids[0]}", "周报分点列")])], "skipped": []}
    ex, bg, mem = make_extractor([out1])
    job = ex.new_job("task", "t")
    conn.execute("UPDATE extraction_jobs SET raw=? WHERE id=?", (json.dumps(out1, ensure_ascii=False), job))
    out = await ex.run(job, mode="conversation", items=items, related=[], drawer="work")
    assert bg.calls == [] and out.raw_reused and len(out.created) == 1
    assert mem.get(out.created[0]).template_version == "extract-1"
    again = await ex.run(job, mode="conversation", items=items, related=[], drawer="work")
    assert again.created == []                                      # 同样的请求编号：不重复写
    assert conn.execute("SELECT count(*) FROM memory_records").fetchone()[0] == 1
    assert conn.execute("SELECT raw, state FROM extraction_jobs WHERE id=?", (job,)).fetchone() == (None, "done")


@pytest.mark.parametrize("reply", ["不，我明确反对这个建议", "另一个问题，周三交", "好，但是改成三段式",
                                   "好但我不接受", "好，改成三段式"])
async def test_only_clear_assent_confirms_agent(make_extractor, history, reply):
    items, (agent, user) = convo(history, ("agent", "建议周报分点列出"), ("you", reply))
    proposal = cand("周报分点列出", [(f"e{agent}", "周报分点列出")], confirm_ref=f"e{user}")
    ex, _, _ = make_extractor([{"candidates": [proposal], "skipped": []}])
    out = await ex.run(ex.new_job("task", "t"), mode="conversation", items=items, related=[], drawer="work")
    assert out.created == [] and out.rejected == [(f"e{agent}", "no_confirm")]


async def test_extractor_keeps_model_selected_shared_record_in_task_drawer(make_extractor, history, tasks):
    items, ids = convo(history, ("you", "审计回复写明项目细节"))
    session = history.get(ids[0]).session_id
    tasks.create(session, "审计", "client", task_id="t_x", drawer="work")
    proposal = cand("审计回复写明项目细节", [(items[0].ref, items[0].text)], drawer="both")
    ex, _, mem = make_extractor([{"candidates": [proposal], "skipped": []}])
    out = await ex.run(ex.new_job("task", "t"), mode="conversation", items=items, related=[], drawer="work")
    assert mem.get(out.created[0]).drawer == "work"
    assert mem.find(drawers=["personal", "both"]) == []


async def test_invalid_model_ref_cannot_put_secrets_in_log(make_extractor, history, conn):
    items, _ = convo(history, ("you", "周报分点列"))
    secret = "sk-" + "z" * 30
    invalid = cand("x", [(secret, "周报分点列")])
    ex, _, _ = make_extractor([{"candidates": [invalid], "skipped": [{"ref": secret, "reason": "one_off"}]}])
    out = await ex.run(ex.new_job("task", "t"), mode="conversation", items=items, related=[], drawer="work")
    assert out.rejected == [("?", "invalid")]
    assert conn.execute("SELECT ref, reason FROM extraction_log ORDER BY id").fetchall() == [
        ("?", "bad_ref"), ("?", "invalid")]


async def test_relate_outcomes_and_drops_are_recorded(make_extractor, history, conn, materials):
    from megent.memory.asklist import AskList
    from megent.memory.relate import Relator

    items, _ = convo(history, ("you", "每周写简报"))
    source = [(items[0].ref, items[0].text)]
    good = cand(items[0].text, source)
    dropped = cand("做事严谨", source, tag="principle", block="deciding", sub_item="deciding.priority")
    ex, bg, mem = make_extractor([{"candidates": [good, dropped], "skipped": []}])
    ask = AskList(conn)
    ex._place = Relator(conn, mem, materials, bg, ask, lambda *_: []).place
    job = ex.new_job("task", "t")
    out = await ex.run(job, mode="conversation", items=items, related=[], drawer="work")
    assert len(out.created) == 1 and out.rejected == [(items[0].ref, "gates")]
    result = json.loads(conn.execute("SELECT result FROM extraction_jobs WHERE id=?", (job,)).fetchone()[0])
    assert result["created"] == out.created
    assert conn.execute("SELECT reason FROM extraction_log WHERE job_id=?", (job,)).fetchone() == ("gates",)

    old = mem.get(out.created[0])
    next_items, _ = convo(history, ("you", "正式报告按月写"))
    update = cand("正式报告按月写", [(next_items[0].ref, next_items[0].text)], context="正式报告时",
                  relation={"kind": "context", "record_id": old.id, "context_old": "写简报时"})
    bg.outputs.append({"candidates": [update], "skipped": []})
    next_out = await ex.run(ex.new_job("task", "t"), mode="conversation", items=next_items, related=[old], drawer="work")
    assert mem.get(next_out.created[0]).context == "正式报告时" and mem.get(old.id).context == "写简报时"

    previous = mem.get(next_out.created[0])
    revised = cand("正式报告改为每季度写", [(next_items[0].ref, next_items[0].text)],
                   relation={"kind": "update", "record_id": previous.id})
    conflict = cand("简报的提交时间有争议", [(next_items[0].ref, next_items[0].text)],
                    relation={"kind": "conflict", "record_id": old.id})
    bg.outputs.append({"candidates": [revised, conflict], "skipped": []})
    outcome = await ex.run(ex.new_job("task", "t"), mode="conversation", items=next_items,
                           related=[old, previous], drawer="work")
    assert outcome.created == outcome.updated and len(outcome.created) == 1
    assert len(outcome.disputed) == len(outcome.asked) == 1
    assert ask.get(outcome.asked[0]).record_id == outcome.disputed[0]
