import pytest
from megent.materials.store import Segment
from megent.memory.asklist import AskList
from megent.memory.extract import Verified
from megent.memory.relate import Relator, near_same
from megent.memory.store import Draft, RecordStatus, RecordType, SourceRef, SourceRole, WriteRejected

@pytest.fixture
def rel(conn, memory, materials):
    from tests.fakes import FakeBg
    bg = FakeBg()
    al = AskList(conn)
    def similar(drawer, content):
        return [r for r in memory.find(drawers=[drawer, "both"], statuses=[RecordStatus.ACTIVE, RecordStatus.GUESS,
                                                                       RecordStatus.DISPUTED])]
    return Relator(conn, memory, materials, bg, al, similar), bg, al

def V(draft, relation="new", related=None, self_desc=False, principle=None, n=0):
    return Verified(n=n, draft=draft, relation=relation, related_id=related, self_description=self_desc,
                    principle=principle, ref="e1")

def mat_src(mid, fp, role=SourceRole.USER_MATERIAL):
    return SourceRef(kind="material", role=role, char_start=0, char_end=2, material_id=mid, chunk_id=1,
                     chunk_loc="p1", fingerprint=fp)

async def test_duplicate_from_user_adds_source(rel, memory, draft_of):
    r, _, _ = rel
    old = memory.create("r0", draft_of()).record_id
    p = await r.place("j", V(draft_of(), "duplicate", old), True)
    assert p.kind == "source_added" and len(memory.get(old).sources) == 2

async def test_user_confirming_a_guess_makes_it_active_and_confirmed(rel, memory, draft_of):
    r, _, al = rel
    g = memory.create("r0", draft_of(content="周报一页以内", sources=(mat_src("mt_1", "f1"),), quotes=("一页",),
                                     status=RecordStatus.GUESS, confirmed=False)).record_id
    ask = al.add(block="speaking", drawer="work", origin="guess", seed="我猜：周报一页以内", record_id=g)
    p = await r.place("j", V(draft_of(content="周报一页以内"), "duplicate", g), True)   # 你说"对，周报就是一页以内"
    rec = memory.get(g)
    assert p.kind == "confirmed" and rec.status is RecordStatus.ACTIVE and rec.confirmed and len(rec.sources) == 2
    assert al.get(ask).status == "answered"
    await r.place("j", V(draft_of(content="周报一页以内"), "duplicate", g), True)          # 崩溃后重跑同一个候选
    assert memory.get(g).version == rec.version


async def test_confirmation_rolls_back_and_retry_answers_already_asked_question(rel, memory, draft_of, monkeypatch):
    r, _, asklist = rel
    guess = draft_of(status=RecordStatus.GUESS)
    record_id = memory.create("original", guess).record_id
    question = asklist.add(block="speaking", drawer="work", origin="guess", seed="确认格式", record_id=record_id)
    asklist.set_status(question, "asked")
    candidate = V(draft_of(), "duplicate", record_id)

    def fail(*args, **kwargs):
        raise WriteRejected("simulated_failure")

    with monkeypatch.context() as patch:
        patch.setattr(memory, "set_status", fail)
        assert (await r.place("j", candidate, True)).reason == "simulated_failure"
    current = memory.get(record_id)
    assert (current.version, current.status, current.confirmed) == (1, RecordStatus.GUESS, False)
    assert len(current.sources) == 1 and asklist.get(question).status == "asked"
    assert (await r.place("j", candidate, True)).kind == "confirmed"
    assert memory.get(record_id).status == RecordStatus.ACTIVE and asklist.get(question).status == "answered"

async def test_repeating_one_side_of_a_dispute_does_not_settle_it(rel, memory, draft_of):
    r, _, _ = rel
    d = memory.create("r0", draft_of(content="周报三页", status=RecordStatus.DISPUTED)).record_id
    p = await r.place("j", V(draft_of(content="周报三页"), "duplicate", d), True)
    assert p.kind == "source_added" and memory.get(d).status is RecordStatus.DISPUTED

async def test_update_from_user_supersedes_old_with_validity(rel, memory, draft_of):
    r, _, _ = rel
    old = memory.create("r0", draft_of(content="周报一页以内")).record_id
    p = await r.place("j", V(draft_of(content="周报两页以内"), "update", old), True)
    assert p.kind == "superseded"
    o, n = memory.get(old), memory.get(p.record_id)
    assert o.status is RecordStatus.SUPERSEDED and o.valid_to is not None
    assert n.status is RecordStatus.ACTIVE and n.supersedes == old
    assert await r.place("j", V(draft_of(content="周报两页以内"), "update", old), True) == p

async def test_update_from_material_marks_disputed_and_asks(rel, memory, draft_of):
    r, _, al = rel
    old = memory.create("r0", draft_of(content="周报一页以内")).record_id
    d = draft_of(content="周报三页", sources=(mat_src("mt_1", "f1"),), quotes=("三页",), status=RecordStatus.ACTIVE)
    p = await r.place("j", V(d, "update", old), True)
    assert p.kind == "disputed" and memory.get(old).status is RecordStatus.ACTIVE
    assert memory.get(p.record_id).status is RecordStatus.DISPUTED
    item = al.get(p.ask_id)
    assert item.origin == "disputed" and old in item.related_ids

async def test_two_contexts_not_flagged_disputed(rel, memory, draft_of):
    r, _, _ = rel
    old = memory.create("r0", draft_of(content="给供应商的邮件写得很短")).record_id
    d = draft_of(content="给审计的邮件写得很完整", context="写给审计时")
    p = await r.place("j", V(d, "context", old), True)
    assert p.kind == "context"
    assert memory.get(p.record_id).status is RecordStatus.ACTIVE and memory.get(old).status is RecordStatus.ACTIVE

async def test_conflict_disputed_and_asked(rel, memory, draft_of):
    r, _, al = rel
    old = memory.create("r0", draft_of(content="周报周五交")).record_id
    p = await r.place("j", V(draft_of(content="周报周一交"), "conflict", old), True)
    assert p.kind == "disputed" and al.get(p.ask_id).origin == "disputed"

def _principle_draft(draft_of, sources, **kw):
    return draft_of(content="立场可以硬，但事实上的硬伤不硬顶", block="deciding", sub_item="deciding.challenged",
                    tag="principle", sources=sources, quotes=tuple("x" for _ in sources),
                    not_applicable="对方指出的是事实错误时", **kw)

PRIN = {"occasions": ["2026 审计回复", "供应商合同谈判"], "new_case": "监管检查时被指出流程缺一步",
        "case_action": "承认缺失，同时说明补救措施", "platitude": False}

async def test_principle_three_gates_pass(rel, memory, draft_of):
    r, _, al = rel
    d = _principle_draft(draft_of, (mat_src("mt_1", "f1"), mat_src("mt_2", "f2")), status=RecordStatus.ACTIVE)
    p = await r.place("j", V(d, principle=PRIN), True)
    rec = memory.get(p.record_id)
    assert rec.tag == "principle" and rec.not_applicable
    assert rec.status is RecordStatus.GUESS                     # 从材料推出来的原则：猜的
    assert any(i.origin == "guess" and i.record_id == rec.id for i in al.open_items())

async def test_principle_one_occasion_becomes_context_preference(rel, memory, draft_of):
    r, _, _ = rel
    d = _principle_draft(draft_of, (mat_src("mt_1", "f1"), mat_src("mt_1", "f1")))
    p = await r.place("j", V(d, principle=PRIN), True)
    rec = memory.get(p.record_id)
    assert rec.tag is None and rec.context == "2026 审计回复"

async def test_platitude_dropped(rel, draft_of):
    r, _, _ = rel
    d = draft_of(content="做事严谨", block="deciding", tag="principle",
                 sources=(mat_src("mt_1", "f1"), mat_src("mt_2", "f2")), quotes=("x", "y"))
    p = await r.place("j", V(d, principle={**PRIN, "new_case": "", "platitude": True}), True)
    assert (p.kind, p.reason) == ("dropped", "gates")

async def test_principle_needs_not_applicable(rel, memory, draft_of):
    r, _, _ = rel
    d = _principle_draft(draft_of, (mat_src("mt_1", "f1"), mat_src("mt_2", "f2")))
    d = Draft(**{**d.__dict__, "not_applicable": None})
    p = await r.place("j", V(d, principle=PRIN), True)
    assert memory.get(p.record_id).tag is None

async def _counter_setup(materials, n):
    ids = []
    for i in range(n):
        res = materials.add(rel_path=f"邮件/{i}.eml", source_no=1, drawer="work", author_class="user", kind="eml",
                            fingerprint=f"fe{i}", size=1, meta={},
                            segments=[Segment("email_body", "email_body", "周报 " + "很长的内容。" * 50, "user")])
        ids.append(f"c{materials.chunks(res.material_id)[0].id}")
    return ids

async def test_said_vs_did_three_counterexamples_dispute(rel, memory, materials, draft_of, conn):
    r, bg, al = rel
    from megent.memory.index import IndexWorker
    refs = await _counter_setup(materials, 3)
    IndexWorker(conn, chunk_text=lambda cid: materials.chunk(cid).text).run_once()
    bg.outputs.append({"counter": [{"ref": x, "why": "超过一页"} for x in refs]})
    d = draft_of(content="Alex 写周报一般很短", block="speaking", sub_item="speaking.words")
    p = await r.place("j", V(d, self_desc=True), True)
    assert p.kind == "disputed"
    assert set(al.get(p.ask_id).related_ids) == set(refs) and al.get(p.ask_id).origin == "said_vs_did"

async def test_said_vs_did_counter_ids_must_be_from_evidence(rel, memory, materials, draft_of, conn):
    r, bg, _ = rel
    from megent.memory.index import IndexWorker
    refs = await _counter_setup(materials, 2)
    IndexWorker(conn, chunk_text=lambda cid: materials.chunk(cid).text).run_once()
    bg.outputs.append({"counter": [{"ref": refs[0], "why": "a"}, {"ref": refs[1], "why": "b"},
                                   {"ref": refs[0], "why": "重复"}, {"ref": "c999999", "why": "编的"}]})
    p = await r.place("j", V(draft_of(content="Alex 写周报一般很短", block="speaking"), self_desc=True), True)
    assert p.kind == "created" and memory.get(p.record_id).status is RecordStatus.ACTIVE


async def test_new_candidate_retry_keeps_result_and_does_not_add_source(rel, memory, draft_of):
    r, bg, asklist = rel
    draft = draft_of(status=RecordStatus.GUESS)
    placed = await r.place("j", V(draft), True)
    asklist.set_status(placed.ask_id, "asked")
    assert await r.place("j", V(draft), True) == placed
    assert len(memory.get(placed.record_id).sources) == 1 and not bg.calls

async def test_teaching_rule_takes_effect_without_check(rel, memory, draft_of):
    r, bg, _ = rel
    p = await r.place("j", V(draft_of(content="以后给供应商的邮件写短点", block="speaking"), self_desc=False), True)
    assert p.kind == "created" and bg.calls == []

async def test_dup_recheck_catches_near_identical(rel, memory, draft_of):
    r, _, _ = rel
    old = memory.create("r0", draft_of(content="给王总的周报分点列出，不超过一页。")).record_id
    p = await r.place("j", V(draft_of(content="给王总的周报分点列出 不超过一页")), True)
    assert p.kind == "source_added" and p.record_id == old

async def test_guess_from_material_asked_only_when_requested(rel, memory, draft_of):
    r, _, al = rel
    d = draft_of(content="Alex 负责 ServiceNow 权限申请系统", block="projects", sub_item="projects.status",
                 type=RecordType.FACT, sources=(mat_src("mt_1", "f1", SourceRole.OTHER_MATERIAL),), quotes=("x",),
                 status=RecordStatus.GUESS)
    await r.place("j", V(d), False)
    assert al.open_items() == []
    d2 = Draft(**{**d.__dict__, "content": "Alex 负责 CyberArk 续约"})
    await r.place("j2", V(d2, n=1), True)
    assert len(al.open_items()) == 1

async def test_related_record_in_other_drawer_or_gone_is_not_touched(rel, memory, draft_of):
    r, _, _ = rel
    pers = memory.create("r0", draft_of(content="周末爬山", drawer="personal")).record_id
    p = await r.place("j", V(draft_of(content="周末去爬山"), "update", pers), True)       # 银行的候选想改个人的
    assert (p.kind, p.reason) == ("dropped", "bad_ref") and memory.get(pers).status is RecordStatus.ACTIVE
    gone = memory.create("r1", draft_of(content="旧的")).record_id
    memory.set_status("r2", gone, 1, RecordStatus.SUPERSEDED, "x")
    p = await r.place("j2", V(draft_of(content="新的"), "duplicate", gone, n=1), True)
    assert (p.kind, p.reason) == ("dropped", "bad_ref") and len(memory.get(gone).sources) == 1

def test_near_same():
    assert near_same("给王总的周报，分点列出。", "给王总的周报 分点列出")
    assert not near_same("周报分点列出", "月报写成一段")


async def test_said_vs_did_is_evidence(rel, memory, materials, draft_of, conn):
    from megent.memory.index import IndexWorker
    from megent.weekly.evidence import Evidence

    r, bg, al = rel
    r.evidence = Evidence(conn)
    refs = await _counter_setup(materials, 3)
    IndexWorker(conn, chunk_text=lambda cid: materials.chunk(cid).text).run_once()
    bg.outputs.append({"counter": [{"ref": x, "why": "超过一页"} for x in refs]})
    d = draft_of(content="Alex 写周报一般很短", block="speaking", sub_item="speaking.words")
    p = await r.place("j-ev", V(d, self_desc=True), True)
    rows = conn.execute("SELECT kind, ref FROM reflect_evidence").fetchall()
    assert ("said_vs_did", f"record:{p.record_id}") in rows

