import pytest
from megent.exam.holdout import DOCS, EMAILS, ExamBank, ExamCandidate, candidate_from, lang_of
from megent.materials.store import Segment

def C(i, kind="email", lang="zh", group=None, date="2026-10-01", fp=None, mid=None):
    g = group or (f"email:internal:{lang}" if kind == "email" else f"doc:docx:{lang}")
    return ExamCandidate(material_id=mid or f"mt_{i}", kind=kind, lang=lang, group_key=g, drawer="work",
                         fingerprint=fp or f"f{i}", message_id=f"<{i}@x>" if kind == "email" else None,
                         prompt={"kind": kind}, reference=f"原文{i}", date=date)

@pytest.fixture
def bank(conn, materials):
    return ExamBank(conn, materials, seed="im_1")

def test_choose_20_emails_5_docs_stratified(bank):
    cands = [C(i, lang="zh" if i % 2 else "en", group=f"email:{'internal' if i % 3 else 'external'}:{'zh' if i % 2 else 'en'}")
             for i in range(30)] + [C(100 + i, kind="doc") for i in range(10)]
    chosen = bank.choose(cands)
    emails = [c for c in chosen if c.kind == "email"]; docs = [c for c in chosen if c.kind == "doc"]
    assert (len(emails), len(docs)) == (EMAILS, DOCS)
    assert {c.lang for c in emails} == {"zh", "en"} and len({c.group_key for c in emails}) == 4
    assert bank.choose(cands) == chosen                     # 同一个种子，抽法一样

def test_fill_with_docs_when_few_emails(bank):
    chosen = bank.choose([C(i) for i in range(5)] + [C(100 + i, kind="doc") for i in range(30)])
    assert sum(c.kind == "email" for c in chosen) == 5 and sum(c.kind == "doc" for c in chosen) == 20

def test_held_out_not_extracted_or_searchable(bank, materials, add_material, conn):
    from megent.memory.index import IndexWorker
    r = add_material(text="原文 We agree", fp="fx")
    w = IndexWorker(conn, chunk_text=lambda c: (x.text if (x := materials.chunk(c)) else None)); w.run_once()
    ids = bank.hold_out([C(1, mid=r.material_id, fp="fx")])
    w.run_once()
    assert materials.get(r.material_id).status == "held_out" and materials.search(["agree"], "work") == []
    assert [i.id for i in bank.items()] == ids

def test_contact_voids_and_replaces(bank, materials, add_material, conn):
    old = add_material(text="旧邮件", rel_path="邮件/a.eml", fp="fa")
    conn.execute("UPDATE materials SET meta=? WHERE id=?", ('{"modified": "2026-09-01"}', old.material_id))
    newer = add_material(text="新写的邮件", rel_path="邮件/b.eml", fp="fb")
    conn.execute("UPDATE materials SET meta=? WHERE id=?",
                 ('{"modified": "2026-11-01", "exam_group": "email:internal:zh", "exam_kind": "email"}',
                  newer.material_id))
    (iid,) = bank.hold_out([C(1, mid=old.material_id, fp="fa")])
    assert bank.guard_file("fa") == [iid]
    items = bank.items()
    assert len(items) == 1 and items[0].replaces == iid and items[0].material_id == newer.material_id
    assert materials.get(newer.material_id).status == "held_out"
    assert [k for _, k, _ in bank.events()] == ["void:contact:file", "replaced"]


def test_holdout_excludes_learned_fingerprints_and_hides_all_copies(bank, materials, add_material, memory, draft_of):
    from megent.memory.store import SourceRef, SourceRole

    learned = add_material(fp="learned")
    chunk = materials.chunks(learned.material_id)[0]
    ref = SourceRef(kind="material", role=SourceRole.USER_MATERIAL, char_start=0, char_end=4,
                    material_id=learned.material_id, chunk_id=chunk.id, chunk_loc=chunk.loc, fingerprint="learned")
    memory.create("learned", draft_of(sources=(ref,)))
    copy = add_material(fp="learned", rel_path="other/learned.docx")
    assert bank.hold_out([C(1, mid=copy.material_id, fp="learned")]) == []

    exam = add_material(fp="reserved")
    existing = add_material(fp="reserved", rel_path="copies/exam.docx", drawer="personal")
    assert bank.hold_out([C(2, mid=exam.material_id, fp="reserved")])
    future = add_material(fp="reserved", rel_path="another/exam.docx")
    assert all(materials.get(mid).status == "held_out" for mid in (existing.material_id, future.material_id))


def test_replacement_never_crosses_drawers(bank, materials, add_material, conn):
    original = add_material(fp="original")
    private = add_material(fp="private", rel_path="private/note.docx", drawer="personal")
    conn.execute("UPDATE materials SET meta=? WHERE id=?",
                 ('{"modified":"2026-11-01","exam_group":"doc:docx:zh","exam_kind":"doc"}', private.material_id))
    (item,) = bank.hold_out([C(1, kind="doc", mid=original.material_id, fp="original")])
    assert bank.guard_file("original") == [item]
    assert bank.items() == [] and materials.get(private.material_id).status == "active"

def test_contact_with_any_linked_version_voids(bank, materials, add_material):
    r = add_material(fp="fv2")
    (iid,) = bank.hold_out([C(1, mid=r.material_id, fp="fv2")])
    bank.link_files(iid, ["fv1", "fcopy"])                  # 同组的旧版本、拷在别处的副本
    assert bank.guard_file("fv1") == [iid] and bank.items() == []
    assert bank.guard_file("fcopy") == []                   # 已经作废了，不重复处理

def test_contact_without_replacement_logged(bank, materials, add_material):
    r = add_material(fp="fz")
    (iid,) = bank.hold_out([C(1, mid=r.material_id, fp="fz")])
    bank.guard_message_id("<1@x>")
    assert bank.items() == [] and ("void:contact:message" in [k for _, k, _ in bank.events()])
    assert "no_replacement" in [k for _, k, _ in bank.events()]

def test_forgotten_material_leaves_exam(bank, materials, add_material):
    r = add_material(fp="fq")
    bank.hold_out([C(1, mid=r.material_id, fp="fq")])
    assert len(bank.on_material_forgotten(r.material_id)) == 1 and bank.items() == []

def test_forgotten_material_clears_question_text_and_answers(bank, materials, add_material, conn):
    r = add_material(text="原文：审计回复不写 We agree", fp="fw")
    (iid,) = bank.hold_out([C(1, mid=r.material_id, fp="fw")])
    conn.execute("INSERT INTO exam_runs (id, label, started_at) VALUES ('er_1', 'l', 'now')")
    conn.execute("INSERT INTO exam_answers (run_id, item_id, draft) VALUES ('er_1', ?, '它写的稿子')", (iid,))
    conn.execute("INSERT INTO cards (id, kind, prompt, options, status, created_at) "
                 "VALUES ('c_b', 'exam_blind', '{\"a\": \"原文\"}', '[]', 'open', 'now')")
    conn.execute("INSERT INTO exam_blind (card_id, run_id, item_id, user_side, at) VALUES ('c_b', 'er_1', ?, 'a', 'now')",
                 (iid,))
    bank.on_material_forgotten(r.material_id)
    assert conn.execute("SELECT prompt, reference, status FROM exam_items WHERE id=?", (iid,)).fetchone() == \
        ("{}", "", "void")
    assert conn.execute("SELECT draft FROM exam_answers WHERE item_id=?", (iid,)).fetchone()[0] == ""
    assert conn.execute("SELECT prompt, status FROM cards WHERE id='c_b'").fetchone() == ("{}", "void")


def test_forgotten_material_clears_sent_item_with_the_same_message_id(bank, materials, add_material, conn):
    copied = add_material(rel_path="mail/local.eml", fp="local")
    conn.execute("UPDATE materials SET meta=? WHERE id=?",
                 ('{"email":{"message_id":" <MixedCase@Example.test> "}}', copied.material_id))
    fields = {"drawer": "work", "lang": "zh", "group_key": "email:internal:zh",
              "prompt": {"subject": "回信"}, "reference": "私人邮件正文", "source_date": "2026-10-01"}
    matched = bank.add_sent_item(message_id="mixedcase@example.test", **fields)
    unrelated = bank.add_sent_item(message_id="other@example.test", **fields)
    materials.delete(copied.material_id)

    assert bank.on_material_forgotten(copied.material_id) == [matched]
    former = bank.item(matched)
    assert former.status == "void" and former.reference == "" and former.prompt == {}
    assert [item.id for item in bank.items()] == [unrelated]
    assert bank.on_material_forgotten(copied.material_id) == []


def test_record_forgotten_voids_known_question(bank, conn):
    k = bank.add_question("known", "work", "known:deciding", {"question": "审计回复里写不写 We agree？"}, "不写",
                          record_ids=["m_a"])
    other = bank.add_question("known", "work", "known:speaking", {"question": "周报几页？"}, "一页", record_ids=["m_b"])
    assert bank.on_record_forgotten("m_a") == [k]
    assert [i.id for i in bank.items()] == [other]
    assert conn.execute("SELECT prompt, reference, void_reason FROM exam_items WHERE id=?", (k,)).fetchone() == \
        ("{}", "", "forgotten:record")
    assert bank.on_record_forgotten("m_a") == []

def test_candidate_from_my_email_and_doc(materials, add_material):
    r = add_material(text="请在周五前报价。\n\nAlex", rel_path="邮件/a.eml", fp="fe",
                     segments=[Segment("body", "email_body", "请在周五前报价。\n\nAlex", "user"),
                               Segment("body#quoted", "email_body", "我们同意所有条款。", "other")])
    m = materials.get(r.material_id)
    m = m.__class__(**{**m.__dict__, "kind": "eml",
                       "meta": {"email": {"from": "Alex <alex@work.example>", "to": ["v@vendor.example"],
                                          "subject": "报价", "message_id": "<m1@bank>"}}})
    c = candidate_from(m, materials.chunks(r.material_id))
    assert c.kind == "email" and c.reference.startswith("请在周五前报价") and c.prompt["quoted"] == "我们同意所有条款。"
    assert c.group_key == "email:external:zh" and c.message_id == "<m1@bank>"

def test_lang_of():
    assert lang_of("请在周五前报价") == "zh" and lang_of("Please send the quote") == "en"
