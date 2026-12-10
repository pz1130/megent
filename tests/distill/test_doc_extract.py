# tests/distill/test_doc_extract.py
import importlib.util, io, zipfile
from email.message import EmailMessage
from pathlib import Path
import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "src" / "megent" / "hostrun" / "scripts" / "doc_extract.py"

@pytest.fixture(scope="module")
def dx():
    spec = importlib.util.spec_from_file_location("doc_extract", SCRIPT)
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    return m

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
CORE = ('<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/">'
        '<dc:creator>Li Wei</dc:creator><cp:lastModifiedBy>Alex Chen</cp:lastModifiedBy>'
        '<dc:title>审计回复</dc:title></cp:coreProperties>')

def make_docx(path):
    doc = (f'<w:document {W}><w:body>'
           '<w:p><w:r><w:t>我们注意到审计意见。</w:t></w:r>'
           '<w:ins w:author="Alex Chen"><w:r><w:t>并已采取措施。</w:t></w:r></w:ins>'
           '<w:del w:author="Alex Chen"><w:r><w:delText>我们同意。</w:delText></w:r></w:del></w:p>'
           '<w:p><w:r><w:t>第二段</w:t></w:r></w:p></w:body></w:document>')
    comments = (f'<w:comments {W}><w:comment w:id="0" w:author="Li Wei"><w:p><w:r><w:t>这里要写日期</w:t></w:r></w:p>'
                '</w:comment><w:comment w:id="1" w:author="Alex Chen"><w:p><w:r><w:t>不写 We agree</w:t></w:r>'
                '</w:p></w:comment></w:comments>')
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", doc); z.writestr("word/comments.xml", comments)
        z.writestr("docProps/core.xml", CORE)

def test_docx_tracked_changes_and_comments(dx, tmp_path):
    p = tmp_path / "a.docx"; make_docx(p)
    r = dx.extract(str(p), 2_000_000)
    assert r["ok"] and r["kind"] == "docx"
    assert (r["meta"]["creator"], r["meta"]["last_modified_by"], r["meta"]["title"]) == ("Li Wei", "Alex Chen", "审计回复")
    segs = {(s["loc"], s["role"]): s for s in r["segments"]}
    assert segs[("p1", "body")]["text"] == "我们注意到审计意见。并已采取措施。"
    assert segs[("ins1", "insertion")]["author"] == "Alex Chen"
    assert segs[("del1", "deletion")]["text"] == "我们同意。"
    assert [(s["author"], s["text"]) for s in r["segments"] if s["role"] == "comment"] == \
        [("Li Wei", "这里要写日期"), ("Alex Chen", "不写 We agree")]

def test_encrypted_office_fails_cleanly(dx, tmp_path):
    p = tmp_path / "locked.docx"; p.write_bytes(b"\xd0\xcf\x11\xe0" + b"\0" * 100)
    r = dx.extract(str(p), 2_000_000)
    assert r == {"ok": False, "error": "not a zip (encrypted?)"}

def test_eml_headers_and_body(dx, tmp_path):
    m = EmailMessage()
    m["From"] = "Alex <alex@work.example>"; m["To"] = "vendor@splunk.example"; m["Subject"] = "Renewal"
    m["Message-ID"] = "<abc@bank.example>"; m["Date"] = "Tue, 03 Nov 2026 10:00:00 +0800"
    m.set_content("Please send 1) quote 2) SOW.\nIf not applicable, just say so.\n\nAlex")
    p = tmp_path / "a.eml"; p.write_bytes(bytes(m))
    r = dx.extract(str(p), 2_000_000)
    assert r["email"]["from"] == "Alex <alex@work.example>" and r["email"]["message_id"] == "<abc@bank.example>"
    assert r["email"]["to"] == ["vendor@splunk.example"]
    assert r["segments"][0]["role"] == "email_body" and "not applicable" in r["segments"][0]["text"]


def test_html_email_quotes_are_attributed_to_others(dx, tmp_path):
    from megent.distill.authorship import assign_authors
    from megent.distill.parse import parsed_from_json

    message = EmailMessage()
    message["From"] = "Alex <alex@example.test>"
    message.set_content('<p>I will review it.</p><blockquote type="cite"><p>Third party says three pages.</p>'
                        '<blockquote>Earlier reply</blockquote></blockquote><p>Regards, Alex</p>', subtype="html")
    file = tmp_path / "reply.eml"
    file.write_bytes(bytes(message))
    parsed = parsed_from_json(dx.extract(str(file), 2_000_000))
    authored = assign_authors(parsed, ["Alex"], False)
    assert [(s.role, s.author) for s in authored.segments] == [
        ("email_body", "user"), ("email_quote", "other"), ("email_quote", "other")]
    assert "Third party" not in authored.segments[0].text

def test_md_gb18030_and_paragraphs(dx, tmp_path):
    p = tmp_path / "a.md"; p.write_bytes("第一段\n\n第二段".encode("gb18030"))
    r = dx.extract(str(p), 2_000_000)
    assert [(s["loc"], s["text"]) for s in r["segments"]] == [("p1", "第一段"), ("p2", "第二段")]

def test_text_cap_sets_truncated(dx, tmp_path):
    p = tmp_path / "big.txt"; p.write_text("\n\n".join("段" * 100 for _ in range(100)), encoding="utf-8")
    r = dx.extract(str(p), 3000)
    assert r["truncated"] and sum(len(s["text"].encode()) for s in r["segments"]) <= 3000

def test_html_drops_script(dx, tmp_path):
    p = tmp_path / "a.html"; p.write_text("<p>正文</p><script>alert(1)</script>", encoding="utf-8")
    assert [s["text"] for s in dx.extract(str(p), 2_000_000)["segments"]] == ["正文"]
