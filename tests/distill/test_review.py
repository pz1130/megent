# tests/distill/test_review.py
import json
import pytest
from megent.cards import CardService
from megent.distill.draft import DraftWriter
from megent.distill.parse import Parsed
from megent.distill.review import ReviewService
from megent.history.store import EntryKind
from megent.materials.store import Segment
from megent.memory.asklist import AskList
from megent.memory.sketch import Sketch
from megent.memory.store import RecordStatus
from megent.memory.worker import Summaries
from megent.outbox import Notifier
from tests.fakes import FakeBg

@pytest.fixture
def rv(conn, home, memory, materials, redactor, history, draft_of):
    bg = FakeBg()
    async def push(m, p): pass
    n = Notifier(conn, lambda: [], push, redactor=redactor)
    cards = CardService(conn, n, push)
    sk = Sketch(conn, memory, bg)
    dw = DraftWriter(conn, home, memory, materials, sk, bg, n, cards)
    parsed = {}
    async def parse_one(path): return parsed["v"]
    closed = []
    async def on_closed():
        if closed and closed[0] == "crash":                  # 测试往 closed 里放 "crash"：这一次在考题那步断电
            closed.pop(0)
            raise RuntimeError("断电")
        closed.append(1)
    svc = ReviewService(conn, memory, dw, Summaries(conn), bg, n, AskList(conn), sk, materials, parse_one,
                        on_closed=on_closed, on_run_done=lambda run_id: closed.append(("run", run_id)))
    a = memory.create("r1", draft_of(content="周报一页以内", block="identity", sub_item="identity.org")).record_id
    g = memory.create("r2", draft_of(content="在读 EMBA", block="identity", status=RecordStatus.GUESS)).record_id
    bg.outputs.append({"lines": []})                                  # 初稿第一页的速写预览
    bg.outputs.append({"conclusion": "", "record_ids": []})           # 只有"身份与角色"一块有记录：一次结论
    return svc, dw, bg, parsed, closed, a, g, history

def msg(history, text):
    s = history.new_session("t_review")
    return history.append(s, EntryKind.USER_MESSAGE, {"text": text, "files": []}, role="user"), text

def last_key(conn):
    return json.loads(conn.execute("SELECT body FROM outgoing ORDER BY id DESC LIMIT 1").fetchone()[0])["text_key"]

async def test_text_correction_replace_supersedes(rv, memory, conn):
    svc, dw, bg, _, _, a, _, history = rv
    await dw.write("draft")
    eid, text = msg(history, "第1章第1条不对，应该是周报两页以内")
    bg.outputs.append({"action": "replace", "new_content": "周报两页以内", "drawer": None})
    assert await svc.correct("1.1", "应该是周报两页以内", eid, text, "op:9") == "memory.fixed"
    old = memory.get(a)
    assert old.status is RecordStatus.SUPERSEDED
    new = [r for r in memory.find(drawers=["work"]) if r.supersedes == a][0]
    assert new.content == "周报两页以内" and new.confirmed and new.sources[0].entry_id == eid

async def test_second_correction_of_same_item_applies_and_retry_does_not(rv, memory, conn):
    svc, dw, bg, _, _, a, _, history = rv
    await dw.write("draft")
    e1, t1 = msg(history, "第1章第1条不对，应该是周报两页以内")
    bg.outputs.append({"action": "replace", "new_content": "周报两页以内", "drawer": None})
    await svc.correct("1.1", "应该是周报两页以内", e1, t1, "op:1")
    calls_before_retry = len(bg.calls)
    await svc.correct("1.1", "应该是周报两页以内", e1, t1, "op:1")             # 同一句话重做一遍
    assert len(bg.calls) == calls_before_retry
    e2, t2 = msg(history, "1.1 还是不对，应该是周报三页以内")
    bg.outputs.append({"action": "replace", "new_content": "周报三页以内", "drawer": None})
    await svc.correct("1.1", "应该是周报三页以内", e2, t2, "op:2")             # 第二次纠正
    latest = memory.current_of(a)
    assert latest.content == "周报三页以内" and latest.status is RecordStatus.ACTIVE
    contents = sorted(r[0] for r in conn.execute("SELECT content FROM memory_records"))
    assert contents.count("周报两页以内") == 1                                   # 重做没有多写一条
    two = [r for r in memory.find(drawers=["work"], statuses=[RecordStatus.SUPERSEDED]) if r.content == "周报两页以内"]
    assert len(two) == 1

async def test_text_correction_wrong_disables_and_asks(rv, memory, conn):
    svc, dw, bg, _, _, a, _, history = rv
    await dw.write("draft")
    eid, text = msg(history, "1.1 不对")
    bg.outputs.append({"action": "wrong", "new_content": None, "drawer": None})
    assert await svc.correct("1.1", "", eid, text, "op:10") == "memory.disabled"
    assert memory.get(a).status is RecordStatus.DISABLED
    assert AskList(conn).open_items()[0].origin == "wrong"

async def test_move_logs_drawer_change(rv, memory, conn):
    svc, dw, *_ = rv
    await dw.write("draft")
    a = rv[5]
    assert await svc.move("1.1", "personal", via="client") is True
    assert memory.get(a).drawer == "personal"
    assert conn.execute("SELECT object_type, to_drawer FROM drawer_changes").fetchall() == [("record", "personal")]

async def test_edited_file_changed_removed_kept(rv, memory, conn, home):
    svc, dw, bg, parsed, _, a, g, _ = rv
    did = await dw.write("draft")
    parsed["v"] = Parsed("docx", {}, [Segment("p0", "body", f"〔档案 {did}〕"),
                                      Segment("p1", "body", "〔1.1〕 周报两页以内（工作）")], None, False)
    back = home.home / "back.docx"; back.write_bytes(b"edited docx bytes")
    changed, removed, kept = await svc.apply_file(back)
    assert (changed, removed, kept) == (1, 1, 0)                     # 1.1 改了，1.2 没了
    assert memory.get(a).status is RecordStatus.SUPERSEDED and memory.get(g).status is RecordStatus.DISABLED
    assert last_key(conn) == "review.file_applied"

async def test_unrelated_docx_is_not_a_review(rv, memory, home):
    svc, dw, bg, parsed, _, a, g, _ = rv
    await dw.write("draft")
    parsed["v"] = Parsed("docx", {}, [Segment("p1", "body", "供应商合同第 1 条"),
                                      Segment("p2", "body", "〔1.1〕 不是我们的编号")], None, False)
    f = home.home / "合同.docx"; f.write_bytes(b"contract")
    assert await svc.apply_file(f) is None
    assert memory.get(a).status is RecordStatus.ACTIVE and memory.get(g).status is RecordStatus.GUESS

async def test_truncated_file_never_implies_deletions(rv, memory, home):
    svc, dw, bg, parsed, _, a, g, _ = rv
    did = await dw.write("draft")
    parsed["v"] = Parsed("docx", {}, [Segment("p0", "body", f"〔档案 {did}〕"),
                                      Segment("p1", "body", "〔1.1〕 周报一页以内（工作）")], None, True)
    f = home.home / "back.docx"; f.write_bytes(b"truncated")
    assert await svc.apply_file(f) == (0, 0, 1)
    assert memory.get(g).status is RecordStatus.GUESS

async def test_item_changed_since_generation_is_skipped(rv, memory, home):
    svc, dw, bg, parsed, _, a, g, _ = rv
    did = await dw.write("draft")
    memory.update("u1", a, 1, {"content": "周报一页半以内"})                 # 生成以后已经在对话里改过
    parsed["v"] = Parsed("docx", {}, [Segment("p0", "body", f"〔档案 {did}〕"),
                                      Segment("p1", "body", "〔1.1〕 周报两页以内（工作）"),
                                      Segment("p2", "body", "〔1.2〕 在读 EMBA（猜的）（工作）")], None, False)
    f = home.home / "back2.docx"; f.write_bytes(b"v2")
    assert await svc.apply_file(f) == (0, 0, 2)
    assert memory.get(a).content == "周报一页半以内" and memory.get(a).status is RecordStatus.ACTIVE

async def test_close_accepts_unchanged_and_asks_guesses_and_generates_sketch(rv, memory, conn):
    svc, dw, bg, _, closed, a, g, _ = rv
    await dw.write("draft")
    bg.outputs.append({"lines": [{"segment": "work", "text": "Alex 周报一页以内。", "record_ids": [a]}]})
    await svc.close()
    assert memory.get(a).confirmed and memory.get(g).status is RecordStatus.GUESS
    assert [i.record_id for i in AskList(conn).open_items()] == [g]
    assert dw.open_draft() is None and closed == [1] and last_key(conn) == "review.closed"
    assert conn.execute("SELECT count(*) FROM sketch_lines").fetchone()[0] == 1

async def test_crash_after_close_is_finished_on_start(rv, memory, conn):
    svc, dw, bg, _, closed, a, g, _ = rv
    await dw.write("draft", run_id="im_1")
    bg.outputs.append({"lines": [{"segment": "work", "text": "Alex 周报一页以内。", "record_ids": [a]}]})
    closed.append("crash")                                     # 速写写完、发了消息，跑考题时断电
    with pytest.raises(RuntimeError):
        await svc.close()
    assert conn.execute("SELECT status FROM drafts").fetchone()[0] == "closing"
    assert memory.get(a).confirmed and not svc.has_open_draft()
    assert await svc.resume_closing() == 1                     # 重启后补做；速写不再生成（只备了一份模型输出）
    assert closed == [1, ("run", "im_1")]
    assert conn.execute("SELECT status FROM drafts").fetchone()[0] == "closed"
    keys = [json.loads(r[0]).get("text_key") for r in conn.execute("SELECT body FROM outgoing")]
    assert keys.count("review.closed") == 1
    assert await svc.resume_closing() == 0

async def test_edited_file_keeps_drawers_apart(rv, memory, materials, conn, home, draft_of):
    from megent.memory.index import IndexWorker
    svc, dw, bg, parsed, _, a, g, _ = rv
    p = memory.create("r3", draft_of(content="周末带孩子游泳", block="identity", sub_item="identity.org",
                                     drawer="personal")).record_id
    bg.outputs.insert(1, {"lines": []})          # PLAN ERRATUM：有了个人的记录，速写预览多一次（个人那一段）
    did = await dw.write("draft")
    num = {dw.item_record(did, n): n for n in ("1.1", "1.2", "1.3")}
    parsed["v"] = Parsed("docx", {}, [Segment("p0", "body", f"〔档案 {did}〕"),
                                      Segment("p1", "body", f"〔{num[a]}〕 周报两页以内（工作）"),
                                      Segment("p2", "body", f"〔{num[g]}〕 在读 EMBA（猜的）（工作）"),
                                      Segment("p3", "body", f"〔{num[p]}〕 周末带孩子去爬山（个人）")], None, False)
    back = home.home / "back3.docx"; back.write_bytes(b"both drawers edited")
    assert await svc.apply_file(back) == (2, 0, 1)
    IndexWorker(conn, chunk_text=lambda c: (x.text if (x := materials.chunk(c)) else None)).run_once()
    assert materials.search(["爬山"], "work") == [] and materials.search(["两页"], "personal") == []
    assert materials.search(["爬山"], "personal") and materials.search(["两页"], "work")
    texts = [r[0] for r in conn.execute("SELECT c.text FROM material_chunks c JOIN materials m "
                                        "ON m.id = c.material_id WHERE m.rel_path LIKE '@review/%'")]
    assert len(texts) == 2 and not any("爬山" in t and "两页" in t for t in texts)

async def test_number_without_dot_uses_latest_summary(rv, conn):
    svc, *_ = rv
    Summaries(conn).save("copyme", "s_1", ["m_a", "m_b"])
    assert svc.resolve("2") == "m_b" and svc.resolve("3") is None


# 计划之外加的一条：draft_done 卡被点，同一个事务里记下确认，后续几步在后台做完（Task 23 实现时补）
async def test_done_card_accepts_in_its_transaction_and_finishes(rv, memory, conn):
    import asyncio
    svc, dw, bg, _, closed, a, g, _ = rv
    did = await dw.write("draft", run_id="im_2")
    bg.outputs.append({"lines": [{"segment": "work", "text": "Alex 周报一页以内。", "record_ids": [a]}]})
    card_id = dw.get(did).card_id
    assert (await dw.cards.answer(card_id, "done", via="client")).accepted
    assert memory.get(a).confirmed and not svc.has_open_draft()
    for _ in range(50):
        if conn.execute("SELECT status FROM drafts").fetchone()[0] == "closed":
            break
        await asyncio.sleep(0.01)
    assert conn.execute("SELECT status FROM drafts").fetchone()[0] == "closed"
    assert closed == [1, ("run", "im_2")] and last_key(conn) == "review.closed"
