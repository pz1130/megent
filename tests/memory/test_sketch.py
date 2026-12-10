# tests/memory/test_sketch.py
import pytest
from megent.memory.sketch import SKETCH_MAX_CHARS, Sketch
from megent.memory.store import RecordStatus

@pytest.fixture
def sk(conn, memory):
    from tests.fakes import FakeBg
    bg = FakeBg()
    return Sketch(conn, memory, bg), bg

def L(segment, text, ids):
    return {"segment": segment, "text": text, "record_ids": ids}

async def test_lines_cite_active_records_only(sk, memory, draft_of):
    s, bg = sk
    a = memory.create("r1", draft_of(content="咨询公司数据部，负责报表与数据分析", drawer="work",
                                     block="identity")).record_id
    g = memory.create("r2", draft_of(content="猜的", status=RecordStatus.GUESS)).record_id
    bg.outputs.append({"lines": [L("work", "Alex 在咨询公司数据部负责报表与数据分析。", [a]),
                                 L("work", "猜的一行", [g]),
                                 L("work", "编出来的一行", ["m_nope"])]})
    await s.regenerate()
    assert [x.text for x in s.lines()] == ["Alex 在咨询公司数据部负责报表与数据分析。"]
    assert g not in bg.calls[0]["user"]                     # 猜的根本不交给模型

async def test_segment_must_match_record_drawers(sk, memory, draft_of):
    s, bg = sk
    p = memory.create("r1", draft_of(content="周末爬山", drawer="personal", block="life")).record_id
    b = memory.create("r2", draft_of(content="英文邮件编号列出", drawer="both", block="speaking")).record_id
    bg.outputs.extend([
        {"lines": [L("work", "周末爬山", [p]), L("both", "英文邮件把要的东西编号列出。", [b])]},
        {"lines": [L("personal", "周末常去爬山。", [p])]},
    ])
    await s.regenerate()
    assert [(x.segment, x.text) for x in s.lines()] == [("both", "英文邮件把要的东西编号列出。"),
                                                       ("personal", "周末常去爬山。")]

async def test_text_for_bank_excludes_personal(sk, memory, draft_of):
    s, bg = sk
    p = memory.create("r1", draft_of(content="周末爬山", drawer="personal", block="life")).record_id
    b = memory.create("r2", draft_of(content="审计", drawer="work", block="projects")).record_id
    bg.outputs.extend([
        {"lines": [L("work", "在做 2026 网络安全审计回复。", [b])]},
        {"lines": [L("personal", "周末常去爬山。", [p]), L("personal", "私下写入审计", [b])]},
    ])
    await s.regenerate()
    assert "爬山" not in s.text_for("work") and "审计" in s.text_for("work")
    assert "审计" not in s.text_for("personal")
    assert "周末爬山" not in bg.calls[0]["user"] and "审计" not in bg.calls[1]["user"]

async def test_total_capped(sk, memory, draft_of):
    s, bg = sk
    ids = [memory.create(f"r{i}", draft_of(content=f"c{i}", drawer="work", block="projects")).record_id
           for i in range(10)]
    bg.outputs.append({"lines": [L("work", "长" * 150, [i]) for i in ids]})
    await s.regenerate()
    assert sum(len(x.text) for x in s.lines()) <= SKETCH_MAX_CHARS and len(s.lines()) == 6

async def test_unconfirmed_principle_not_in_sketch(sk, memory, draft_of):
    s, bg = sk
    pr = memory.create("r1", draft_of(content="立场可以硬", block="deciding", tag="principle",
                                      confirmed=False)).record_id
    ok = memory.create("r2", draft_of(content="事实硬伤不硬顶", block="deciding", tag="principle",
                                      confirmed=True)).record_id
    bg.outputs.append({"lines": [L("work", "立场可以硬。", [pr]), L("work", "事实上的硬伤不硬顶。", [ok])]})
    await s.regenerate()
    assert [x.text for x in s.lines()] == ["事实上的硬伤不硬顶。"]

async def test_drop_record_removes_lines_immediately(sk, memory, draft_of):
    s, bg = sk
    a = memory.create("r1", draft_of(content="a", block="projects")).record_id
    b = memory.create("r2", draft_of(content="b", block="projects")).record_id
    bg.outputs.append({"lines": [L("work", "一行", [a]), L("work", "两条撑着的一行", [a, b]), L("work", "另一行", [b])]})
    await s.regenerate()
    assert s.drop_record(a) == 2 and [x.text for x in s.lines()] == ["另一行"]

async def test_diff_reports_changed_lines(sk, memory, draft_of):
    s, bg = sk
    a = memory.create("r1", draft_of(content="a", block="projects")).record_id
    bg.outputs.append({"lines": [L("work", "旧的一行", [a])]})
    await s.regenerate()
    bg.outputs.append({"lines": [L("work", "新的一行", [a])]})
    d = await s.regenerate()
    assert d.added == ("新的一行",) and d.removed == ("旧的一行",)

async def test_stale_lines_disappear_on_read(sk, memory, draft_of):
    s, bg = sk
    a = memory.create("r1", draft_of(content="审计", drawer="work", block="projects")).record_id
    b = memory.create("r2", draft_of(content="ServiceNow", drawer="work", block="projects")).record_id
    c = memory.create("r3", draft_of(content="CyberArk", drawer="work", block="projects")).record_id
    bg.outputs.append({"lines": [L("work", "在做审计回复。", [a]), L("work", "在做 ServiceNow。", [b]),
                                 L("work", "在做 CyberArk 续约。", [c])]})
    await s.regenerate()
    memory.update("u1", a, 1, {"drawer": "personal"})                        # 改到个人
    memory.update("u2", b, 1, {"content": "ServiceNow 已上线"})              # 被纠正：版本变了
    memory.set_status("u3", c, 1, RecordStatus.SUPERSEDED, "x")
    assert s.text_for("work") == "" and s.lines() == []

async def test_late_result_after_forget_is_not_saved(sk, memory, draft_of):
    s, bg = sk
    from megent.models.background import BgResult
    a = memory.create("r1", draft_of(content="审计", drawer="work", block="projects")).record_id
    async def slow_json(job, template_version, system, user, schema, slot=None):
        memory.erase("forget:x", a, "forget")                                  # 生成途中被忘掉
        return {"lines": [L("work", "在做审计回复。", [a])]}, BgResult("{}", 1, 1, "p", "m")
    bg.complete_json = slow_json
    await s.regenerate()
    assert s.lines() == []

async def test_draft_lines_do_not_save(sk, memory, draft_of):
    s, bg = sk
    a = memory.create("r1", draft_of(content="a", block="projects")).record_id
    bg.outputs.append({"lines": [L("work", "预览", [a])]})
    assert [x.text for x in await s.draft_lines()] == ["预览"] and s.lines() == []
