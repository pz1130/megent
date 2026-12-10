# tests/copyme/test_session.py
import json
import pytest
from megent.cards import CardService
from megent.copyme.session import CopyMe, IDLE_S
from megent.distill.parse import Parsed
from megent.exam.holdout import ExamBank
from megent.history.search import HistorySearch
from megent.history.store import EntryKind
from megent.materials.store import Segment
from megent.memory.asklist import AskList, AskPicker
from megent.memory.extract import Extractor
from megent.memory.recall import Recall
from megent.memory.relate import Relator
from megent.memory.sketch import Sketch
from megent.memory.store import MemoryStore, RecordStatus
from megent.memory.worker import Summaries
from megent.outbox import Notifier
from tests.fakes import FakeBg, FakeClock

def cand(content, ref, quote, **kw):
    c = {"type": "preference", "tag": None, "content": content, "block": "speaking", "sub_item": "speaking.audience",
         "drawer": "work", "project": None, "context": None, "not_applicable": None, "terms": [], "valid_from": None,
         "valid_to": None, "sources": [{"ref": ref, "quote": quote}], "confirm_ref": None, "inferred": False,
         "self_description": False, "relation": {"kind": "new", "record_id": None, "context_old": None},
         "principle": None}
    c.update(kw); return c

ASK = lambda q: {"decision": "ask", "question": q, "known_ids": [], "same_as": None}

@pytest.fixture
def cm(conn, history, materials, checks, redactor, settings, monkeypatch):
    bg = FakeBg()
    async def push(m, p): pass
    n = Notifier(conn, lambda: [], push, redactor=redactor)
    cards = CardService(conn, n, push)
    mem = MemoryStore(conn, checks=checks)
    al = AskList(conn)
    picker = AskPicker(conn, mem, al)
    monkeypatch.setattr(picker, "ensure_empty_items", lambda: 0)      # 测试里只问自己放进去的那几条
    relator = Relator(conn, mem, materials, bg, al, lambda d, c: mem.find(drawers=[d, "both"]))
    ex = Extractor(conn, mem, materials, bg, checks, names=lambda: ["Alex"], place=relator.place)
    rc = Recall(conn, mem, HistorySearch(conn), materials, history)
    exam = ExamBank(conn, materials, "s")
    clock = FakeClock()
    parsed = {}
    async def parse_one(p): return parsed["v"]
    c = CopyMe(conn, history=history, memory=mem, recall=rc, picker=picker, asklist=al, extractor=ex,
               materials=materials, sketch=Sketch(conn, mem, bg), summaries=Summaries(conn), notifier=n, cards=cards,
               bg=bg, settings=settings, exam=exam, parse_one=parse_one, push=push, clock=clock)
    return dict(c=c, bg=bg, al=al, mem=mem, conn=conn, history=history, clock=clock, parsed=parsed, exam=exam,
                cards=cards)

def texts(conn):
    out = []
    for kind, body in conn.execute("SELECT kind, body FROM outgoing ORDER BY id"):
        b = json.loads(body)
        out.append(b.get("text_key") or b.get("text") or kind)
    return out

def say(env, text):
    s = env["c"].session_id()
    eid = env["history"].append(s, EntryKind.USER_MESSAGE, {"text": text, "files": []}, role="user", channel="client")
    return eid

async def test_start_sends_banner_and_first_question(cm):
    cm["al"].add(block="speaking", drawer="both", origin="empty", seed="被催时怎么回")
    cm["bg"].outputs.append(ASK("供应商第三次催你签字，你一般怎么回？"))
    await cm["c"].start("client")
    assert cm["c"].active() and texts(cm["conn"]) == ["copyme.started", "供应商第三次催你签字，你一般怎么回？"]
    assert cm["conn"].execute("SELECT count(*) FROM tasks").fetchone()[0] == 0            # 不建任务

async def test_replay_after_next_question_does_not_reuse_answer(cm):
    cm["al"].add(block="speaking", drawer="both", origin="empty", seed="被催")
    cm["al"].add(block="collab", drawer="both", origin="empty", seed="汇报长短")
    cm["al"].add(block="working", drawer="both", origin="empty", seed="开会")
    cm["bg"].outputs.append(ASK("被催时怎么回？"))
    await cm["c"].start("client")
    q1 = cm["conn"].execute("SELECT question_id FROM copyme_state").fetchone()[0]
    eid = say(cm, "先说明卡在哪一步，再给一个日期")
    cm["bg"].outputs.append({"candidates": [cand("被催时先说明卡在哪一步", f"e{eid}", "先说明卡在哪一步")], "skipped": []})
    cm["bg"].outputs.append(ASK("给领导汇报一般多长？"))
    await cm["c"].on_message("先说明卡在哪一步，再给一个日期", [], "client", eid, op_id="op:7")
    q2 = cm["conn"].execute("SELECT question_id FROM copyme_state").fetchone()[0]
    n_calls = len(cm["bg"].calls)
    # 第二题已经发出、路由还没把这一条标成 done 时崩溃；重启后路由按同一个 op 重放：
    await cm["c"].on_message("先说明卡在哪一步，再给一个日期", [], "client", eid, op_id="op:7")
    assert len(cm["bg"].calls) == n_calls                          # 没再提取，也没再出题
    assert cm["conn"].execute("SELECT question_id FROM copyme_state").fetchone()[0] == q2
    status = dict(cm["conn"].execute("SELECT id, status FROM questions").fetchall())
    assert status[q1] == "answered" and status[q2] == "asked"     # 旧回答没配给第二题
    assert cm["conn"].execute("SELECT count(*) FROM memory_records").fetchone()[0] == 1

async def test_replay_after_extraction_asks_next_question_once(cm, monkeypatch):
    cm["al"].add(block="speaking", drawer="both", origin="empty", seed="被催")
    cm["al"].add(block="collab", drawer="both", origin="empty", seed="汇报长短")
    cm["bg"].outputs.append(ASK("被催时怎么回？"))
    await cm["c"].start("client")
    eid = say(cm, "先说明卡在哪一步")
    cm["bg"].outputs.append({"candidates": [cand("被催时先说明卡在哪一步", f"e{eid}", "先说明卡在哪一步")], "skipped": []})
    real_next = cm["c"]._next_question
    async def crash(*a, **k):
        raise RuntimeError("断电")
    monkeypatch.setattr(cm["c"], "_next_question", crash)
    with pytest.raises(RuntimeError):
        await cm["c"].on_message("先说明卡在哪一步", [], "client", eid, op_id="op:8")   # 提取完、出下一题前断电
    monkeypatch.setattr(cm["c"], "_next_question", real_next)
    cm["bg"].outputs.append(ASK("给领导汇报一般多长？"))
    await cm["c"].on_message("先说明卡在哪一步", [], "client", eid, op_id="op:8")
    assert cm["conn"].execute("SELECT count(*) FROM memory_records").fetchone()[0] == 1
    assert cm["conn"].execute("SELECT count(*) FROM questions").fetchone()[0] == 2         # 第二题只出了一次

async def test_answer_extracted_before_next_question(cm):
    cm["al"].add(block="speaking", drawer="both", origin="empty", seed="被催")
    cm["al"].add(block="collab", drawer="both", origin="empty", seed="汇报长短")
    cm["bg"].outputs.append(ASK("被催时怎么回？"))
    await cm["c"].start("client")
    eid = say(cm, "先说明卡在哪一步，再给一个日期")
    cm["bg"].outputs.append({"candidates": [cand("被催时先说明卡在哪一步，再给一个日期", f"e{eid}", "先说明卡在哪一步，再给一个日期",
                                                 drawer="both")], "skipped": []})
    cm["bg"].outputs.append(ASK("汇报要长还是短？"))
    await cm["c"].on_message("先说明卡在哪一步，再给一个日期", [], "client", eid)
    assert "被催时先说明卡在哪一步" in cm["bg"].calls[-1]["user"]                # 下一个问题已经看得到刚记下的
    assert texts(cm["conn"])[-1] == "汇报要长还是短？"

async def test_known_answer_is_not_asked(cm, draft_of):
    known = cm["mem"].create("r0", draft_of(content="Alex 的上级是王总", block="people", sub_item="people.boss")).record_id
    from megent.memory.index import IndexWorker
    IndexWorker(cm["conn"]).run_once()
    cm["al"].add(block="people", drawer="work", origin="empty", seed="上级是谁 王总")
    cm["al"].add(block="collab", drawer="both", origin="empty", seed="汇报长短")
    cm["bg"].outputs.append({"decision": "skip_known", "question": None, "known_ids": [known], "same_as": None})
    cm["bg"].outputs.append(ASK("汇报要长还是短？"))
    await cm["c"].start("client")
    assert texts(cm["conn"]) == ["copyme.started", "汇报要长还是短？"]

async def test_unverifiable_skip_is_asked_anyway(cm):
    cm["al"].add(block="people", drawer="work", origin="empty", seed="上级")
    cm["bg"].outputs.append({"decision": "skip_known", "question": "你的上级是谁？", "known_ids": ["m_nope"],
                             "same_as": None})
    await cm["c"].start("client")
    assert texts(cm["conn"])[-1] == "你的上级是谁？"

async def test_same_question_not_asked_again(cm):
    a = cm["al"].add(block="speaking", drawer="both", origin="empty", seed="被催")
    cm["bg"].outputs.append(ASK("被催时怎么回？"))
    await cm["c"].start("client")
    eid = say(cm, "跳过")
    cm["al"].add(block="speaking", drawer="both", origin="empty", seed="被催的时候怎么回")
    old_q = cm["conn"].execute("SELECT id FROM questions").fetchone()[0]
    cm["bg"].outputs.append({"decision": "skip_same", "question": None, "known_ids": [], "same_as": old_q})
    await cm["c"].on_message("跳过", [], "client", eid)
    assert texts(cm["conn"])[-1] == "copyme.no_more"
    assert cm["al"].get(a).status == "skipped"

async def test_skip_and_later_commands(cm):
    a = cm["al"].add(block="speaking", drawer="both", origin="empty", seed="a")
    b = cm["al"].add(block="collab", drawer="both", origin="empty", seed="b")
    cm["bg"].outputs.extend([ASK("问题一？"), ASK("问题二？")])
    await cm["c"].start("client")
    await cm["c"].on_message("跳过", [], "client", say(cm, "跳过"))
    cm["bg"].outputs.append(ASK("不会再出现"))
    await cm["c"].on_message("ask later", [], "client", say(cm, "ask later"))
    assert cm["al"].get(a).status == "skipped" and cm["al"].get(b).status == "later"

async def test_teaching_rule_replies_with_undo_card(cm):
    cm["al"].add(block="speaking", drawer="both", origin="empty", seed="x")
    cm["bg"].outputs.append(ASK("问题？"))
    await cm["c"].start("client")
    eid = say(cm, "以后给供应商的邮件写短点")
    cm["bg"].outputs.append({"candidates": [cand("给供应商的邮件写短点", f"e{eid}", "给供应商的邮件写短点")],
                             "skipped": []})
    cm["bg"].outputs.append({"decision": "ask", "question": None, "known_ids": [], "same_as": None})
    await cm["c"].on_message("以后给供应商的邮件写短点", [], "client", eid)
    t = texts(cm["conn"])
    assert "memory.remembered" in t and "card" in t

async def test_said_vs_did_dispute_asked_right_away(cm, materials, add_material):
    from megent.memory.index import IndexWorker
    refs = []
    for i in range(3):
        r = add_material(text="周报 " + "很长的内容。" * 50, rel_path=f"邮件/{i}.eml", fp=f"fe{i}")
        refs.append(f"c{materials.chunks(r.material_id)[0].id}")
    IndexWorker(cm["conn"], chunk_text=lambda c: materials.chunk(c).text).run_once()
    cm["al"].add(block="speaking", drawer="both", origin="empty", seed="写周报")
    cm["bg"].outputs.append(ASK("你写周报一般多长？"))
    await cm["c"].start("client")
    eid = say(cm, "我写周报一般很短")
    cm["bg"].outputs.append({"candidates": [cand("Alex 写周报一般很短", f"e{eid}", "我写周报一般很短", self_description=True)],
                             "skipped": []})
    cm["bg"].outputs.append({"counter": [{"ref": x, "why": "超过一页"} for x in refs]})
    cm["bg"].outputs.append(ASK("你说一般很短，但最近这 3 封都超过一页。以哪个为准？还是分场合？"))
    await cm["c"].on_message("我写周报一般很短", [], "client", eid)
    assert "以哪个为准" in texts(cm["conn"])[-1]
    assert "said_vs_did" in cm["bg"].calls[-1]["user"] or "超过一页" in cm["bg"].calls[-1]["user"]

async def test_file_in_copyme_learned_and_exam_contact_checked(cm, home, monkeypatch):
    seen = []
    monkeypatch.setattr(cm["exam"], "guard_import", lambda fp, mid: seen.append(fp) or False)
    cm["al"].add(block="speaking", drawer="both", origin="empty", seed="x")
    cm["bg"].outputs.append(ASK("问题？"))
    await cm["c"].start("client")
    f = home.home / "随笔.md"; f.write_text("Alex 写的随笔")
    cm["parsed"]["v"] = Parsed("md", {}, [Segment("p1", "body", "我写东西先说结论。\n\n——Alex")], None, False)
    cm["bg"].outputs.append({"candidates": [], "skipped": []})
    cm["bg"].outputs.append(ASK("下一题？"))
    await cm["c"].on_message("", [f], "client", say(cm, ""))
    import hashlib
    assert seen == [hashlib.sha256(f.read_bytes()).hexdigest()]
    assert "copyme.file_learned" in texts(cm["conn"])

async def test_end_summary_numbered_with_drawers_and_sketch_changes(cm):
    cm["al"].add(block="speaking", drawer="both", origin="empty", seed="x")
    cm["bg"].outputs.append(ASK("问题？"))
    await cm["c"].start("client")
    eid = say(cm, "给审计的邮件写完整")
    cm["bg"].outputs.append({"candidates": [cand("给审计的邮件写完整", f"e{eid}", "给审计的邮件写完整")], "skipped": []})
    cm["bg"].outputs.append({"decision": "ask", "question": None, "known_ids": [], "same_as": None})
    await cm["c"].on_message("给审计的邮件写完整", [], "client", eid)
    cm["bg"].outputs.clear()                                      # 没有要问的了：上面多放的那个决定没用上
    rid = cm["conn"].execute("SELECT id FROM memory_records").fetchone()[0]
    cm["bg"].outputs.append({"lines": [{"segment": "work", "text": "给审计的邮件写完整。", "record_ids": [rid]}]})
    await cm["c"].end("user")
    body = json.loads(cm["conn"].execute("SELECT body FROM outgoing ORDER BY id DESC LIMIT 1 OFFSET 1").fetchone()[0])
    assert "1. 【说话的样子】给审计的邮件写完整（工作）" in body["text"] and "＋ 给审计的邮件写完整。" in body["text"]
    assert body["record_ids"] == [rid] and texts(cm["conn"])[-1] == "copyme.ended"
    assert Summaries(cm["conn"]).resolve(1) == rid and not cm["c"].active()

async def test_idle_ten_minutes_ends(cm):
    cm["al"].add(block="speaking", drawer="both", origin="empty", seed="x")
    cm["bg"].outputs.append(ASK("问题？"))
    await cm["c"].start("client")
    cm["clock"].advance(IDLE_S - 1)
    assert await cm["c"].idle_check() is False
    cm["clock"].advance(2)
    assert await cm["c"].idle_check() is True and not cm["c"].active()

async def test_end_while_question_pending_then_restart(cm):
    import asyncio
    cm["al"].add(block="speaking", drawer="both", origin="empty", seed="a")
    cm["al"].add(block="collab", drawer="both", origin="empty", seed="b")
    gate = asyncio.Event()
    real = cm["bg"].complete_json
    from megent.models.background import BgResult
    async def slow_first(*a, **k):
        if not gate.is_set():
            await gate.wait()
            return ASK("迟到的旧问题？"), BgResult("{}", 1, 1, "p", "m")
        return await real(*a, **k)
    cm["bg"].complete_json = slow_first
    first = asyncio.create_task(cm["c"].start("client"))
    await asyncio.sleep(0.05)
    await cm["c"].end("user")
    assert any(p.startswith("copyme:") for p in cm["bg"].cancelled)
    gate.set()
    cm["bg"].outputs.append(ASK("新会话的问题？"))
    await cm["c"].start("client")
    await first
    t = texts(cm["conn"])
    assert "迟到的旧问题？" not in t and t[-1] == "新会话的问题？"
    qid = cm["conn"].execute("SELECT question_id, session_id FROM copyme_state").fetchone()
    assert cm["conn"].execute("SELECT session_id, text FROM questions WHERE id=?", (qid[0],)).fetchone() == \
        (qid[1], "新会话的问题？")

async def test_unanswered_question_can_be_asked_next_time(cm):
    a = cm["al"].add(block="speaking", drawer="both", origin="empty", seed="x")
    cm["bg"].outputs.append(ASK("问题？"))
    await cm["c"].start("client")
    await cm["c"].end("user")
    assert cm["al"].get(a).status == "open"
