# tests/distill/test_authorship.py
from megent.distill.authorship import assign_authors, has_signature, matches_name, split_email_body
from megent.distill.parse import Parsed
from megent.materials.store import Segment

N = ["Alex Chen", "Alex"]

def P(meta=None, segs=None, email=None, kind="docx"):
    return Parsed(kind=kind, meta=meta or {}, segments=segs or [Segment("p1", "body", "正文")], email=email,
                  truncated=False)

def test_office_creator_me():
    assert assign_authors(P({"creator": "Alex Chen", "last_modified_by": "Alex Chen"}), N, False).author_class == "user"
    assert assign_authors(P({"creator": "", "last_modified_by": "Alex"}), N, False).author_class == "user"

def test_mixed_doc_body_other_my_insertion_mine():
    segs = [Segment("p1", "body", "李伟写的正文"), Segment("ins1", "insertion", "我加的一句", author="Alex Chen"),
            Segment("comment1", "comment", "不写 We agree", author="Alex Chen")]
    a = assign_authors(P({"creator": "Li Wei", "last_modified_by": "Alex Chen"}, segs), N, False)
    assert a.author_class == "mixed"
    assert [s.author for s in a.segments] == ["other", "user", "user"]

def test_comment_by_colleague_in_my_doc_is_other():
    segs = [Segment("p1", "body", "我的正文"), Segment("comment1", "comment", "这里要写日期", author="Li Wei")]
    a = assign_authors(P({"creator": "Alex Chen", "last_modified_by": "Alex Chen"}, segs), N, False)
    assert [s.author for s in a.segments] == ["user", "other"]

def test_quoted_reply_in_my_email_is_other():
    body = "请在周五前给我报价。\n\nAlex\n\n-----Original Message-----\nFrom: vendor\n我们同意所有条款。"
    a = assign_authors(P(segs=[Segment("body", "email_body", body)], email={"from": "Alex <alex@work.example>"},
                         kind="eml"), N, False)
    assert a.author_class == "user"
    assert [(s.loc, s.author) for s in a.segments] == [("body", "user"), ("body#quoted", "other")]
    assert "同意所有条款" not in a.segments[0].text

def test_email_from_other_is_other():
    a = assign_authors(P(segs=[Segment("body", "email_body", "Hi Alex")], email={"from": "Li Wei <li@x.com>"},
                         kind="eml"), N, False)
    assert a.author_class == "other" and a.segments[0].author == "other"

def test_signature_and_folder_and_unknown():
    signed = P(segs=[Segment("p1", "body", "结论先说。\n\n——Alex")], kind="md")
    assert assign_authors(signed, N, False).author_class == "user"
    plain = P(segs=[Segment("p1", "body", "一段笔记")], kind="md")
    assert assign_authors(plain, N, False).author_class == "other"
    assert assign_authors(plain, N, True).author_class == "user"

def test_name_match_whole_token():
    assert matches_name("Alex <alex@work.example>", N) and matches_name("alex chen", N)
    assert not matches_name("AlexB Ltd", N) and not matches_name(None, N)

def test_tracked_changes_from_real_parser_output(tmp_path):
    """从解析脚本的输出一路走到作者判断，不手造姓名。"""
    import importlib.util
    from pathlib import Path
    from megent.distill.parse import parsed_from_json
    from tests.distill.test_doc_extract import make_docx
    spec = importlib.util.spec_from_file_location(
        "doc_extract", Path(__file__).resolve().parents[2] / "src" / "megent" / "hostrun" / "scripts" / "doc_extract.py")
    dx = importlib.util.module_from_spec(spec); spec.loader.exec_module(dx)
    p = tmp_path / "a.docx"; make_docx(p)                     # 李伟建的，你改过：你的插入、删除、批注，李伟的批注
    a = assign_authors(parsed_from_json(dx.extract(str(p), 2_000_000)), N, False)
    by = {(s.role, s.text): s.author for s in a.segments}
    assert a.author_class == "mixed"
    assert by[("insertion", "并已采取措施。")] == "user" and by[("deletion", "我们同意。")] == "user"
    assert by[("comment", "不写 We agree")] == "user" and by[("comment", "这里要写日期")] == "other"
    assert by[("body", "我们注意到审计意见。并已采取措施。")] == "other"

async def test_real_word_deletion_never_becomes_a_record(tmp_path, materials, make_extractor):
    """真实的 Word 删除修订：解析 → 作者判断 → 材料库 → 提取，删去的文字到不了记忆。"""
    import importlib.util
    from pathlib import Path
    from megent.distill.parse import parsed_from_json
    from megent.memory.extract import items_from_chunks
    from tests.distill.test_doc_extract import make_docx
    from tests.memory.test_extract import cand
    spec = importlib.util.spec_from_file_location(
        "doc_extract", Path(__file__).resolve().parents[2] / "src" / "megent" / "hostrun" / "scripts" / "doc_extract.py")
    dx = importlib.util.module_from_spec(spec); spec.loader.exec_module(dx)
    p = tmp_path / "a.docx"; make_docx(p)
    a = assign_authors(parsed_from_json(dx.extract(str(p), 2_000_000)), N, False)
    r = materials.add(rel_path="工作/审计/回复.docx", source_no=1, drawer="work", author_class=a.author_class,
                      kind="docx", fingerprint="fpw", size=1, meta={}, segments=a.segments)
    items = items_from_chunks(materials.get(r.material_id), materials.chunks(r.material_id))
    deleted = [i for i in items if "已删去" in i.label]
    assert [(i.text, i.who) for i in deleted] == [("我们同意。", "user_material")]      # 你删的，作者判成你
    ex, _, mem = make_extractor([{"candidates": [cand("审计回复写我们同意", [(deleted[0].ref, "我们同意")],
                                                      block="deciding")], "skipped": []}])
    out = await ex.run(ex.new_job("material", r.material_id), mode="material", items=items, related=[],
                       drawer="work")
    assert out.created == [] and [x for _, x in out.rejected] == ["old_view"]

def test_split_email_body_chinese_header():
    own, quoted = split_email_body("好的，收到。\n\n发件人：张三\n内容……")
    assert own.strip() == "好的，收到。" and quoted.startswith("发件人")
