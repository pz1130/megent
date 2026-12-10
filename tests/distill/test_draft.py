# tests/distill/test_draft.py
import json
import docx
import pytest
from megent.cards import CardService
from megent.distill.draft import DraftWriter, MAX_ITEMS_PER_CHAPTER
from megent.i18n import set_default_lang
from megent.memory.sketch import Sketch
from megent.memory.store import RecordStatus
from megent.outbox import Notifier
from tests.fakes import FakeBg

@pytest.fixture
def dw(conn, home, memory, materials, redactor):
    bg = FakeBg()
    async def push(m, p): pass
    n = Notifier(conn, lambda: [], push, redactor=redactor)
    cards = CardService(conn, n, push)
    return DraftWriter(conn, home, memory, materials, Sketch(conn, memory, bg), bg, n, cards), bg, cards

def paras(path):
    return [p.text for p in docx.Document(str(path)).paragraphs]

def chapter_outputs(n, ids_per_chapter=None):
    return [{"conclusion": "", "record_ids": []} for _ in range(n)]

async def test_docx_structure_and_marks(dw, memory, draft_of, conn):
    w, bg, cards = dw
    a = memory.create("r1", draft_of(content="咨询公司数据部，负责报表与数据分析", block="identity",
                                     sub_item="identity.org")).record_id
    memory.create("r2", draft_of(content="在读 EMBA", block="identity", sub_item="identity.study",
                                 status=RecordStatus.GUESS))
    bg.outputs.append({"lines": [{"segment": "work", "text": "Alex 在咨询公司负责数据分析。", "record_ids": [a]}]})
    bg.outputs.append({"conclusion": "Alex 在咨询公司管数据分析。", "record_ids": [a]})
    bg.outputs.extend([{"conclusion": "", "record_ids": []}] * 8)
    did = await w.write("draft", run_id="im_1")
    row = w.open_draft()
    ps = paras(row.file_path)
    assert ps[0] == "关于你（初稿）" and ps[1] == f"〔档案 {did}〕"
    assert "（预览：通读完以后才正式生成）" in ps and "Alex 在咨询公司负责数据分析。" in ps
    assert "第 1 章　身份与角色" in ps and "Alex 在咨询公司管数据分析。" in ps
    assert any(p.startswith("〔1.1〕 咨询公司数据部") for p in ps)
    assert any(p.startswith("〔1.2〕 在读 EMBA（猜的）") for p in ps)
    assert any(p.startswith("还空着的小项：") and "怎么称呼你" in p for p in ps)
    assert w.item_record(did, "1.1") == a

async def test_profile_docx_contains_no_quotes(dw, memory, draft_of):
    w, bg, _ = dw
    memory.create("r1", draft_of(content="周报分点列", quotes=("这句原话不该出现在文件里",)))
    bg.outputs.extend([{"conclusion": "", "record_ids": []}] * 9)
    await w.write("profile")
    text = "\n".join(paras(w._last_path))
    assert "这句原话不该出现在文件里" not in text and "周报分点列" in text

async def test_chapter_conclusion_ids_verified(dw, memory, draft_of):
    w, bg, _ = dw
    memory.create("r1", draft_of(content="a", block="identity"))
    bg.outputs.append({"lines": []})
    bg.outputs.append({"conclusion": "编出来的结论", "record_ids": ["m_nope"]})
    bg.outputs.extend([{"conclusion": "", "record_ids": []}] * 8)
    await w.write("draft")
    assert "编出来的结论" not in paras(w.open_draft().file_path)

async def test_items_capped_with_more_line(dw, memory, draft_of):
    w, bg, _ = dw
    for i in range(MAX_ITEMS_PER_CHAPTER + 3):
        memory.create(f"r{i}", draft_of(content=f"项目 {i}", block="projects", sub_item="projects.status"))
    bg.outputs.append({"lines": []}); bg.outputs.extend([{"conclusion": "", "record_ids": []}] * 9)
    await w.write("draft")
    ps = paras(w.open_draft().file_path)
    assert sum(p.startswith("〔3.") for p in ps) == MAX_ITEMS_PER_CHAPTER
    assert "另有 3 条没列出，见“我的档案”。" in ps

async def test_draft_sent_as_file_with_card(dw, memory, draft_of, conn):
    w, bg, cards = dw
    rid = memory.create("r1", draft_of()).record_id
    bg.outputs.append({"lines": []}); bg.outputs.extend([{"conclusion": "", "record_ids": []}] * 9)
    await w.write("draft")
    rows = conn.execute("SELECT kind, body FROM outgoing ORDER BY id").fetchall()
    kinds = [r[0] for r in rows]
    assert kinds == ["file", "text", "card"]
    body = json.loads(rows[0][1])
    assert body["name"] == "关于你（初稿）.docx" and rid in body["record_ids"]
    assert json.loads(rows[1][1])["text_key"] == "import.draft_sent"
    assert cards.get(json.loads(rows[2][1])["card_id"]).kind == "draft_done"

async def test_record_forgotten_or_changed_while_writing(dw, memory, draft_of, conn):
    import asyncio
    w, bg, _ = dw
    a = memory.create("r1", draft_of(content="周报交给王总", block="identity", sub_item="identity.org")).record_id
    b = memory.create("r2", draft_of(content="周报两页以内", block="identity", sub_item="identity.org")).record_id
    bg.outputs.append({"conclusion": "Alex 的周报交给王总，两页以内。", "record_ids": [a, b]})
    bg.outputs.extend([{"conclusion": "", "record_ids": []}] * 8)
    gate, original = asyncio.Event(), bg.complete_json
    async def slow(*args, **kw):
        await gate.wait()
        return await original(*args, **kw)
    bg.complete_json = slow
    job = asyncio.create_task(w.write("profile"))
    await asyncio.sleep(0.01)
    memory.erase("forget:a", a, "forget")                          # 等模型写章节时，你忘掉了 a
    memory.update("fix:b", b, 1, {"content": "周报一页以内"})          # 又把 b 改了
    gate.set()
    did = await job
    text = "\n".join(paras(w._last_path))
    assert "王总" not in text and "两页" not in text and "周报一页以内" in text   # 旧正文和用到它们的结论都没进文件
    body = json.loads(conn.execute("SELECT body FROM outgoing WHERE kind='file'").fetchone()[0])
    assert a not in body["record_ids"] and b in body["record_ids"]
    assert w.item_record(did, "1.1") == b and w.item_version(did, "1.1") == memory.get(b).version
    assert w.item_text(did, "1.1") == "周报一页以内"

async def test_headings_follow_language_contents_do_not(dw, memory, draft_of):
    w, bg, _ = dw
    memory.create("r1", draft_of(content="审计回复不写 We agree", block="deciding"))
    bg.outputs.extend([{"conclusion": "", "record_ids": []}] * 9)
    set_default_lang("en")
    try:
        await w.write("profile")
    finally:
        set_default_lang("zh-Hans")
    ps = paras(w._last_path)
    assert ps[0] == "My profile" and "Chapter 7. How you decide" in ps
    assert any("审计回复不写 We agree" in p for p in ps)
