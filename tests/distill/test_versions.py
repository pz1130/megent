# tests/distill/test_versions.py
from megent.distill.versions import revision_segments, version_key, version_rank
from megent.materials.store import Segment

def test_version_key_groups():
    keys = {version_key(p) for p in ["审计/回复v1.docx", "审计/回复 v2.docx", "审计/回复_final.docx",
                                     "审计/回复 20261003.docx", "审计/回复（终稿）.docx", "审计/回复 (1).docx"]}
    assert keys == {"审计/回复.docx"}
    assert version_key("审计/回复.docx") != version_key("采购/回复.docx")

def test_version_rank_orders():
    paths = ["a/报告v2.docx", "a/报告v10.docx", "a/报告v1.docx"]
    assert sorted(paths, key=lambda p: version_rank(p, {})) == ["a/报告v1.docx", "a/报告v2.docx", "a/报告v10.docx"]
    assert version_rank("a/x 20261003.docx", {}) < version_rank("a/x 20261105.docx", {})

def test_revision_segments_format():
    old = [Segment("p1", "body", "我们同意审计意见", "user"), Segment("p2", "body", "附件一", "user")]
    new = [Segment("p1", "body", "我们注意到审计意见，并已采取措施", "user"), Segment("p2", "body", "附件一", "user"),
           Segment("p3", "body", "附件二", "user")]
    segs = revision_segments(old, new, "v1", "v2")
    assert [(s.loc, s.role, s.author) for s in segs] == [("v1->v2:p1", "revision", "user"), ("v1->v2:p3", "revision", "user")]
    assert segs[0].text == "改前：我们同意审计意见\n改后：我们注意到审计意见，并已采取措施"
    assert segs[1].text == "改前：（没有）\n改后：附件二"
