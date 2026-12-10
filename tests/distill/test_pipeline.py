# tests/distill/test_pipeline.py
import asyncio, json
from dataclasses import replace
import pytest
from megent.cards import CardService
from megent.distill.inventory import Selection
from megent.distill.parse import FileSnapshot, ParseFailed, Parsed
from megent.distill.pipeline import ImportPipeline, RunState
from megent.exam.holdout import ExamBank
from megent.history.search import HistorySearch
from megent.materials.store import Segment, fingerprint_of
from megent.memory.extract import Extractor
from megent.memory.index import IndexWorker
from megent.memory.recall import Recall
from megent.memory.store import MemoryStore
from megent.outbox import Notifier
from tests.fakes import FakeBg

class FakeParse:
    def __init__(self, table):
        self.table, self.calls, self.started, self.stopped = table, [], False, False
        self.sandbox = self
    async def start(self): self.started = True
    async def stop(self): self.stopped = True; return True
    async def parse(self, src, kind):
        self.calls.append(src.name)
        parsed = self.table.get(src.name)
        if parsed is None:
            parsed = Parsed(kind, {"creator": "Alex Chen"}, [Segment("p1", "body", f"{src.name} 的正文")],
                            None, False)
        if isinstance(parsed, ParseFailed):
            return parsed
        return replace(parsed, snapshot=FileSnapshot(fingerprint_of(src), src.stat().st_size))

class BgWithUsage(FakeBg):
    """每次调用都记一行 model_calls，用量可以设。"""
    def __init__(self, conn, settings, per_call=(1000, 100)):
        super().__init__(); self.conn, self.settings, self.per_call = conn, settings, per_call
    async def complete_json(self, job, template_version, system, user, schema, slot=None):
        from megent.models.background import BgResult
        self.calls.append({"job": job, "user": user})
        self.conn.execute("INSERT INTO model_calls (job, template_version, slot, provider, model, input_tokens, "
                          "output_tokens, ok, at) VALUES (?, ?, 'background', 'anthropic', 'm', ?, ?, 1, 'now')",
                          (job, template_version, *self.per_call))
        return {"candidates": [], "skipped": []}, BgResult("{}", *self.per_call, "anthropic", "m")
    def spent(self, prefix):
        from megent.models.background import spent_for
        return spent_for(self.conn, self.settings, prefix)

@pytest.fixture
def make(conn, home, settings, materials, history, checks, redactor, monkeypatch):
    def _f(files, table=None, per_call=(1000, 100), trial=2):
        monkeypatch.setattr("megent.distill.pipeline.TRIAL_FILES", trial)
        for rel, text in files.items():
            p = home.import_dir / rel; p.parent.mkdir(parents=True, exist_ok=True); p.write_text(text)
        settings.set("models.providers", [{"id": "anthropic", "kind": "anthropic", "context_size": 200000}])
        settings.set("models.slots", {"work": {"provider": "anthropic", "model": "w"}, "background": None, "screen": None})
        sent = []
        async def push(m, p): sent.append((m, p))
        notifier = Notifier(conn, lambda: [], push, redactor=redactor)
        cards = CardService(conn, notifier, push)
        bg = BgWithUsage(conn, settings, per_call)
        mem = MemoryStore(conn, checks=checks)
        ex = Extractor(conn, mem, materials, bg, checks, names=lambda: settings.get("profile.names"))
        parse = FakeParse(table or {})
        drafts = []
        async def write_draft(run_id): drafts.append(run_id)
        pl = ImportPipeline(conn, home, settings, materials, ex, bg, notifier, cards, ExamBank(conn, materials, "s"),
                            Recall(conn, mem, HistorySearch(conn), materials, history), IndexWorker(conn),
                            parse_factory=lambda run_id: parse, user_home=home.home / "nohome", write_draft=write_draft)
        return pl, bg, parse, cards, drafts
    return _f

def bodies(conn):
    return [json.loads(r[0]) for r in conn.execute("SELECT body FROM outgoing ORDER BY id")]

def state(conn, run_id):
    return conn.execute("SELECT state FROM import_runs WHERE id=?", (run_id,)).fetchone()[0]

def select_all(inv, names=("Alex Chen", "Alex")):
    nos = [s.no for s in inv.sources]
    return Selection(selected=nos, mine=[], drawers={}, names=list(names), extra_excludes=[])

async def test_confirm_parses_holds_out_and_runs_trial_only(make, conn):
    pl, bg, parse, cards, _ = make({f"工作/{i}.md": "x" for i in range(5)})
    run, inv = pl.new_run()
    assert bodies(conn)[-1]["text_key"] == "import.inventory_ready"
    await pl.confirm(run, select_all(inv)); await pl.wait_idle()
    assert state(conn, run) == RunState.TRIAL_DONE
    assert len(parse.calls) == 5 and len(bg.calls) == 2
    b = bodies(conn)
    assert b[-2]["text_key"] == "import.trial_done" and "card_id" in b[-1]
    assert cards.get(b[-1]["card_id"]).kind == "import_trial"

async def test_full_run_waits_for_trial_approval(make, conn):
    pl, bg, _, cards, _ = make({f"工作/{i}.md": "x" for i in range(5)})
    run, inv = pl.new_run(); await pl.confirm(run, select_all(inv)); await pl.wait_idle()
    await asyncio.sleep(0.05)
    assert len(bg.calls) == 2
    card = bodies(conn)[-1]["card_id"]
    await cards.answer(card, "run_all", via="client"); await pl.wait_idle()
    assert len(bg.calls) == 5 and state(conn, run) == RunState.SUMMARY

async def test_cost_guard_pauses_at_one_point_five(make, conn):
    pl, bg, _, cards, _ = make({f"工作/{i}.md": "x" for i in range(6)}, per_call=(10_000, 0), trial=1)
    run, inv = pl.new_run(); await pl.confirm(run, select_all(inv)); await pl.wait_idle()
    await cards.answer(bodies(conn)[-1]["card_id"], "run_all", via="client"); await pl.wait_idle()
    assert state(conn, run) == RunState.PAUSED_COST
    n = len(bg.calls)
    b = bodies(conn)
    assert b[-2]["text_key"] == "import.cost_paused" and cards.get(b[-1]["card_id"]).kind == "import_cost"
    await cards.answer(b[-1]["card_id"], "continue", via="client"); await pl.wait_idle()
    assert len(bg.calls) > n

@pytest.mark.parametrize("resume", [False, True])
async def test_over_budget_trial_stops_before_the_next_paid_call(make, conn, resume):
    pl, bg, _, cards, _ = make({f"工作/{i}.md": str(i) for i in range(4)}, per_call=(100_000, 0), trial=1)
    run, inv = pl.new_run()
    await pl.confirm(run, select_all(inv))
    await pl.wait_idle()
    assert len(bg.calls) == 1
    if resume:
        conn.execute("UPDATE import_runs SET state='full', card_id=NULL WHERE id=?", (run,))
        await pl.resume()
    else:
        await cards.answer(bodies(conn)[-1]["card_id"], "run_all", via="client")
    await pl.wait_idle()
    assert state(conn, run) == RunState.PAUSED_COST
    assert len(bg.calls) == 1

async def test_stop_cancels_import_and_its_model_calls(make, conn):
    pl, bg, parse, cards, _ = make({f"工作/{i}.md": "x" for i in range(5)})
    run, inv = pl.new_run(); await pl.confirm(run, select_all(inv)); await pl.wait_idle()
    await cards.answer(bodies(conn)[-1]["card_id"], "run_all", via="client")
    items = await pl.cancel()
    assert parse.stopped and items == []
    await pl.wait_idle()
    assert state(conn, run) == RunState.CANCELLED and any(p.startswith(f"import:{run}") for p in bg.cancelled)
    assert bodies(conn)[-1]["text_key"] == "import.cancelled"
    assert await pl.cancel() == []

async def test_stop_recovers_parser_from_a_failed_import_after_another_run(make, conn):
    pl, _, parser, _, _ = make({"工作/a.md": "x"})
    async def broken_parse(src, kind):
        raise RuntimeError("parser failed")

    async def failed_stop():
        return False

    parser.parse = broken_parse
    parser.stop = failed_stop
    run, inv = pl.new_run()
    await pl.confirm(run, select_all(inv))
    await pl.wait_idle()
    assert state(conn, run) == RunState.FAILED

    next_parser = FakeParse({})
    pl._parse_factory = lambda _: next_parser
    next_run, inv = pl.new_run()
    await pl.confirm(next_run, select_all(inv))
    await pl.wait_idle()
    assert next_run != run and next_parser.stopped
    assert await pl.cancel() == [(f"import:{run}", parser.sandbox)]
    assert await pl.cancel() == []

async def test_deselected_sources_and_excludes_are_not_extracted(make, conn, materials):
    pl, bg, _, cards, _ = make({"工作/a.md": "x", "工作/b.md": "y", "笔记/c.md": "z"}, trial=1)
    run, inv = pl.new_run(); await pl.confirm(run, select_all(inv)); await pl.wait_idle()
    await cards.answer(bodies(conn)[-1]["card_id"], "adjust", via="client"); await pl.wait_idle()
    est_before = json.loads(conn.execute("SELECT estimate FROM import_runs WHERE id=?", (run,)).fetchone()[0])
    run2, inv2 = pl.new_run()
    work_no = [x.no for x in inv2.sources if x.name == "工作"][0]
    sel = Selection(selected=[work_no], mine=[], drawers={}, names=["Alex"], extra_excludes=["工作/b.md"])
    n = len(bg.calls)
    await pl.confirm(run, sel); await pl.wait_idle()
    rows = dict(conn.execute("SELECT rel_path, status FROM import_files WHERE run_id=?", (run,)).fetchall())
    trial_file = [p for p, st in rows.items() if st == "extracted"]
    assert rows["笔记/c.md"] in ("skipped", "extracted") and rows["工作/b.md"] in ("skipped", "extracted")
    sent = " ".join(c["user"] for c in bg.calls[n:])
    for skipped in [p for p, st in rows.items() if st == "skipped"]:
        assert skipped.split("/")[-1] not in sent
        mid = conn.execute("SELECT material_id FROM import_files WHERE run_id=? AND rel_path=?", (run, skipped)).fetchone()[0]
        assert mid is None or materials.get(mid).status == "deleted"
    est_after = json.loads(conn.execute("SELECT estimate FROM import_runs WHERE id=?", (run,)).fetchone()[0])
    assert est_after["input_tokens"] < est_before["input_tokens"]

async def test_adjust_reclassifies_only_the_unextracted_files(make, conn):
    table = {f"{i}.md": Parsed("md", {}, [Segment("p1", "body", f"正文{i}")], None, False) for i in range(4)}
    pl, bg, _, cards, _ = make({f"工作/{name}": name for name in table}, table=table, trial=1)
    run, inv = pl.new_run()
    src = inv.sources[0].no
    await pl.confirm(run, Selection([src], [], {src: "work"}, [], []))
    await pl.wait_idle()
    await cards.answer(bodies(conn)[-1]["card_id"], "adjust", via="client")
    _, inv = pl.new_run()
    await pl.confirm(run, Selection([src], [src], {src: "personal"}, [], []))
    await pl.wait_idle()
    rows = conn.execute(
        "SELECT f.phase, m.drawer, m.author_class FROM import_files f JOIN materials m ON m.id=f.material_id "
        "WHERE f.run_id=? AND f.status='extracted' ORDER BY f.phase", (run,)).fetchall()
    assert rows == [("full", "personal", "user")] * 3 + [("trial", "work", "other")]
    assert len(bg.calls) == 4

async def test_resume_after_crash_does_not_reextract_done_files(make, conn):
    pl, bg, _, cards, _ = make({f"工作/{i}.md": "x" for i in range(5)})
    run, inv = pl.new_run(); await pl.confirm(run, select_all(inv)); await pl.wait_idle()
    conn.execute("UPDATE import_runs SET state='full' WHERE id=?", (run,))        # 像是点了"跑全部"之后崩了
    done_before = conn.execute("SELECT count(*) FROM import_files WHERE run_id=? AND status='extracted'",
                               (run,)).fetchone()[0]
    await pl.resume(); await pl.wait_idle()
    assert len(bg.calls) == 5 and done_before == 2

async def test_crash_mid_file_reuses_groups_and_saved_output(make, conn, monkeypatch):
    monkeypatch.setattr("megent.distill.pipeline.CALL_TOKENS", 10)          # 让一份材料分成 4 组
    table = {"a.md": Parsed("md", {"creator": "Alex Chen"},
                            [Segment(f"p{i}", "body", f"第{i}段" + "字" * 30) for i in range(4)], None, False)}
    pl, bg, _, cards, _ = make({"工作/a.md": "x"}, table=table, trial=1)
    original = bg.complete_json
    calls = {"n": 0}
    async def crash_on_third(*a, **k):
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("断电")
        return await original(*a, **k)
    bg.complete_json = crash_on_third
    run, inv = pl.new_run(); await pl.confirm(run, select_all(inv)); await pl.wait_idle()
    groups = conn.execute("SELECT group_no, job_id, status FROM import_chunks WHERE run_id=? ORDER BY group_no",
                          (run,)).fetchall()
    assert len(groups) == 4 and [g[2] for g in groups][:2] == ["done", "done"]
    jobs_before = {g[1] for g in groups}
    bg.complete_json = original
    conn.execute("UPDATE import_runs SET state='trial' WHERE id=?", (run,))
    await pl.resume(); await pl.wait_idle()
    groups2 = conn.execute("SELECT job_id, status FROM import_chunks WHERE run_id=?", (run,)).fetchall()
    assert {g[0] for g in groups2} == jobs_before and all(g[1] == "done" for g in groups2)
    assert len(bg.calls) == 4                                  # 前两组没有重做：成功的调用一共 4 次

async def test_held_out_version_group_does_not_leak(make, conn, monkeypatch):
    v1 = Parsed("docx", {"creator": "Alex Chen"}, [Segment("p1", "body", "独特字眼甲乙丙 第一版" + "正文" * 120)],
                None, False)
    v2 = Parsed("docx", {"creator": "Alex Chen"}, [Segment("p1", "body", "独特字眼丁戊己 第二版" + "正文" * 120)],
                None, False)
    pl, bg, _, _, _ = make({"工作/报告v1.docx": "1", "工作/报告v2.docx": "2", "工作/别的.md": "x"},
                           table={"报告v1.docx": v1, "报告v2.docx": v2}, trial=5)
    monkeypatch.setattr("megent.exam.holdout.DOCS", 1)
    monkeypatch.setattr("megent.exam.holdout.EMAILS", 0)
    run, inv = pl.new_run(); await pl.confirm(run, select_all(inv)); await pl.wait_idle()
    held = {r[0] for r in conn.execute("SELECT rel_path FROM import_files WHERE run_id=? AND status='held_out'", (run,))}
    assert held == {"工作/报告v1.docx", "工作/报告v2.docx"}
    active_text = " ".join(r[0] for r in conn.execute(
        "SELECT c.text FROM material_chunks c JOIN materials m ON m.id = c.material_id WHERE m.status = 'active'"))
    sent = " ".join(c["user"] for c in bg.calls)
    for phrase in ("甲乙丙", "丁戊己"):
        assert phrase not in active_text and phrase not in sent

@pytest.mark.parametrize("legacy_partial", [False, True])
async def test_resume_completes_entire_exam_group_before_extraction(make, conn, monkeypatch, legacy_partial):
    v1 = Parsed("docx", {"creator": "Alex"}, [Segment("p1", "body", "旧暗号 " + "正文" * 120)], None, False)
    v2 = Parsed("docx", {"creator": "Alex"}, [Segment("p1", "body", "新暗号 " + "正文" * 120)], None, False)
    monkeypatch.setattr("megent.exam.holdout.DOCS", 1)
    monkeypatch.setattr("megent.exam.holdout.EMAILS", 0)
    pl, bg, _, _, _ = make({"工作/报告v1.docx": "1", "工作/报告v2.docx": "2"},
                           table={"报告v1.docx": v1, "报告v2.docx": v2}, trial=5)
    run, inv = pl.new_run()
    with monkeypatch.context() as patch:
        def interrupt(*args):
            raise RuntimeError("interrupted after question write")

        patch.setattr(pl._exam, "link_files", interrupt)
        await pl.confirm(run, select_all(inv))
        await pl.wait_idle()
    assert state(conn, run) == RunState.FAILED
    assert pl._exam.items() == []

    if legacy_partial:
        from megent.exam.holdout import candidate_from

        mid = conn.execute("SELECT material_id FROM import_files WHERE rel_path='工作/报告v2.docx'").fetchone()[0]
        old = pl._materials.get(mid)
        assert pl._exam.hold_out([candidate_from(old, pl._materials.chunks(mid))])
    conn.execute("UPDATE import_runs SET state='parsing' WHERE id=?", (run,))
    await pl.resume()
    await pl.wait_idle()
    assert state(conn, run) == RunState.TRIAL_DONE
    assert bg.calls == []
    assert conn.execute("SELECT status FROM import_files ORDER BY rel_path").fetchall() == [("held_out",)] * 2
    assert len(pl._exam.items()) == 1

async def test_touching_older_held_out_version_voids_question(make, conn, monkeypatch, materials, home):
    from megent.materials.store import fingerprint_of
    v1 = Parsed("docx", {"creator": "Alex Chen"}, [Segment("p1", "body", "第一版" + "正文" * 120)], None, False)
    v2 = Parsed("docx", {"creator": "Alex Chen"}, [Segment("p1", "body", "第二版" + "正文" * 120)], None, False)
    pl, _, _, _, _ = make({"工作/报告v1.docx": "1", "工作/报告v2.docx": "2"},
                          table={"报告v1.docx": v1, "报告v2.docx": v2}, trial=5)
    monkeypatch.setattr("megent.exam.holdout.DOCS", 1)
    monkeypatch.setattr("megent.exam.holdout.EMAILS", 0)
    run, inv = pl.new_run(); await pl.confirm(run, select_all(inv)); await pl.wait_idle()
    bank = ExamBank(conn, materials, "s")
    (item,) = bank.items()
    assert item.fingerprint == fingerprint_of(home.import_dir / "工作/报告v2.docx")   # 题挂在最新那版上
    # 之后你在"复制我"里发来了旧的 v1：
    assert bank.guard_file(fingerprint_of(home.import_dir / "工作/报告v1.docx")) == [item.id]
    assert bank.items() == []

@pytest.mark.parametrize("same_bytes", [False, True])
async def test_imported_exam_copy_voids_question_and_replaces_it(make, conn, materials, add_material, same_bytes):
    copy_text = "email file bytes"
    email = {"from": "Alex <alex@example.com>", "subject": "Subject", "message_id": "<same@example.com>"}
    parsed = Parsed("eml", {"modified": "2026-10-01"}, [Segment("p1", "email_body", "EXAM COPY")], email, False)
    pl, bg, *_ = make({"工作/copy.eml": copy_text}, table={"copy.eml": parsed})
    run, inv = pl.new_run()
    src = inv.sources[0].no
    from megent.exam.holdout import candidate_from
    fp = fingerprint_of(pl._paths.import_dir / "工作/copy.eml") if same_bytes else "original"
    group = "email:external:en"
    original = add_material(text="Original exam answer", rel_path="邮件/original.eml", fp=fp)
    replacement = add_material(text="Replacement exam answer", rel_path="邮件/replacement.eml", fp="new")
    for mid, modified, message_id in [(original.material_id, "2026-09-01", email["message_id"]),
                                       (replacement.material_id, "2026-11-01", "<new@example.com>")]:
        meta = {"modified": modified, "email": {**email, "message_id": message_id},
                "exam_group": group, "exam_kind": "email"}
        conn.execute("UPDATE materials SET meta=? WHERE id=?", (json.dumps(meta), mid))
    mid = original.material_id
    original_item, = pl._exam.hold_out([candidate_from(materials.get(mid), materials.chunks(mid))])
    await pl.confirm(run, Selection([src], [], {src: "work"}, ["Alex"], []))
    await pl.wait_idle()
    item, = pl._exam.items()
    assert item.replaces == original_item and item.material_id == replacement.material_id
    assert conn.execute("SELECT status FROM import_files WHERE run_id=?", (run,)).fetchone() == ("held_out",)
    assert bg.calls == []

async def test_older_import_is_superseded_when_newer_version_was_already_in_the_library(make, conn, materials):
    newer = materials.add(rel_path="工作/报告v2.docx", source_no=1, drawer="work", author_class="user", kind="docx",
                          fingerprint="existing", size=4, meta={}, segments=[Segment("p1", "body", "NEW", "user")])
    older = Parsed("docx", {"creator": "Alex"}, [Segment("p1", "body", "OLD")], None, False)
    pl, bg, *_ = make({"工作/报告v1.docx": "1"}, table={"报告v1.docx": older})
    run, inv = pl.new_run()
    src = inv.sources[0].no
    await pl.confirm(run, Selection([src], [], {src: "work"}, ["Alex"], []))
    await pl.wait_idle()
    assert materials.get(newer.material_id).status == "active"
    assert conn.execute("SELECT status FROM import_files WHERE run_id=?", (run,)).fetchone() == ("superseded",)
    assert bg.calls == []

async def test_old_version_in_same_import_is_not_learned_as_current(make, conn, monkeypatch):
    import re
    from megent.models.background import BgResult
    from tests.memory.test_extract import cand
    v1 = Parsed("docx", {"creator": "Alex Chen"}, [Segment("p1", "body", "我们同意审计意见")], None, False)
    v2 = Parsed("docx", {"creator": "Alex Chen"}, [Segment("p1", "body", "我们注意到审计意见，并已采取措施")],
                None, False)
    monkeypatch.setattr("megent.exam.holdout.DOCS", 0)
    monkeypatch.setattr("megent.exam.holdout.EMAILS", 0)
    pl, bg, _, _, _ = make({"工作/回复v1.docx": "1", "工作/回复v2.docx": "2"},
                           table={"回复v1.docx": v1, "回复v2.docx": v2}, trial=5)
    async def answer(job, template_version, system, user, schema, slot=None):
        bg.calls.append({"job": job, "user": user})
        # PLAN ERRATUM：Task 9 审阅修正后，"改动"材料只把"改后"发给模型（"改前"整段不发）。
        # 模型照样拿"改动"那一段的编号、引用"改前"的旧说法，想把它记成观点
        m = re.search(r"\[(c\d+)\][^\[]*?版本改动", user)
        cands = [cand("审计回复写我们同意", [(m.group(1), "我们同意审计意见")], block="deciding")] if m else []
        return {"candidates": cands, "skipped": []}, BgResult("{}", 10, 10, "anthropic", "m")
    bg.complete_json = answer
    run, inv = pl.new_run(); await pl.confirm(run, select_all(inv)); await pl.wait_idle()
    rows = dict(conn.execute("SELECT rel_path, status FROM import_files WHERE run_id=?", (run,)).fetchall())
    assert rows["工作/回复v1.docx"] == "superseded" and rows["工作/回复v2.docx"] == "extracted"
    sent = [c["user"] for c in bg.calls]
    assert any("我们注意到审计意见" in u for u in sent)                          # "改后"照常送去提取
    assert all("我们同意审计意见" not in u for u in sent)                         # 旧说法（"改前"）根本不发给模型
    assert conn.execute("SELECT count(*) FROM memory_records WHERE content LIKE '%同意%'").fetchone()[0] == 0
    assert "old_view" in [r[0] for r in conn.execute("SELECT reason FROM extraction_log")]

async def test_paused_latest_version_gives_no_revision_material(make, conn):
    from megent.db import now_iso
    from megent.materials.store import span_hash
    v1 = Parsed("docx", {"creator": "Alex Chen"}, [Segment("p1", "body", "我们同意审计意见")], None, False)
    v2 = Parsed("docx", {"creator": "Alex Chen"}, [Segment("p1", "body", "我们注意到审计意见，并已采取措施")],
                None, False)
    h, n = span_hash("找不回来的一段")
    conn.execute("INSERT INTO no_relearn (kind, fingerprint, chunk_loc, char_start, char_end, rel_path, text_hash, "
                 "text_len, at) VALUES ('material', 'old', 'p1', 0, 7, '工作/回复v2.docx', ?, ?, ?)", (h, n, now_iso()))
    pl, bg, _, _, _ = make({"工作/回复v1.docx": "1", "工作/回复v2.docx": "2"},
                           table={"回复v1.docx": v1, "回复v2.docx": v2}, trial=5)
    run, inv = pl.new_run(); await pl.confirm(run, select_all(inv)); await pl.wait_idle()
    rows = dict(conn.execute("SELECT rel_path, status FROM import_files WHERE run_id=?", (run,)).fetchall())
    assert rows["工作/回复v2.docx"] == "paused"
    assert conn.execute("SELECT count(*) FROM materials WHERE kind='revision' AND status='active'").fetchone()[0] == 0
    assert all("我们注意到审计意见" not in c["user"] for c in bg.calls)            # "改后"的文字也没送出去

async def test_relearn_paused_material_is_not_extracted(make, conn, materials):
    from megent.db import now_iso
    from megent.materials.store import span_hash
    h, n = span_hash("审计回复不写 We agree")
    conn.execute("INSERT INTO no_relearn (kind, fingerprint, chunk_loc, char_start, char_end, rel_path, text_hash, "
                 "text_len, at) VALUES ('material', 'old', 'p1', 0, 15, '工作/a.md', ?, ?, ?)", (h, n, now_iso()))
    pl, bg, _, _, _ = make({"工作/a.md": "x", "工作/b.md": "y"}, trial=5)           # a.md 的正文里找不到那段
    run, inv = pl.new_run(); await pl.confirm(run, select_all(inv)); await pl.wait_idle()
    rows = dict(conn.execute("SELECT rel_path, status FROM import_files WHERE run_id=?", (run,)).fetchall())
    assert rows["工作/a.md"] == "paused" and rows["工作/b.md"] == "extracted"
    assert all("a.md 的正文" not in c["user"] for c in bg.calls)
    assert "material.relearn_paused" in [b.get("text_key") for b in bodies(conn)]

async def test_secrets_in_material_never_reach_model_or_store(make, conn, materials):
    table = {"0.md": Parsed("md", {"creator": "Alex Chen"},
                            [Segment("p1", "body", "token: sk-ant-api03-" + "q" * 40 + " 身份证 11010519491231002X")],
                            None, False)}
    pl, bg, _, _, _ = make({"工作/0.md": "x"}, table=table, trial=1)
    run, inv = pl.new_run(); await pl.confirm(run, select_all(inv)); await pl.wait_idle()
    assert all("qqqqqqqq" not in c["user"] and "11010519491231002X" not in c["user"] for c in bg.calls)
    texts = [r[0] for r in conn.execute("SELECT text FROM material_chunks")]
    assert texts and all("qqqqqqqq" not in t and "11010519491231002X" not in t for t in texts)
    kinds = sorted(r[0] for r in conn.execute("SELECT kind FROM secret_findings WHERE run_id=?", (run,)))
    assert kinds == ["cn_id", "secret"]
    assert pl.findings(run)[0].keys() == {"rel_path", "loc", "kind"}

async def test_secrets_in_metadata_cannot_reach_exam_prompt(make, conn):
    token = "sk-ant-api03-" + "q" * 40
    table = {"a.eml": Parsed("eml", {"title": token}, [Segment("p1", "email_body", "Clean body")],
                             {"from": "Alex <alex@example.com>", "subject": token, "to": [token]}, False)}
    pl, bg, *_ = make({"工作/a.eml": "bytes"}, table=table)
    run, inv = pl.new_run()
    await pl.confirm(run, select_all(inv))
    await pl.wait_idle()
    assert token not in conn.execute("SELECT meta FROM materials").fetchone()[0]
    assert token not in conn.execute("SELECT prompt FROM exam_items").fetchone()[0]
    assert bg.calls == []
    assert {f["loc"] for f in pl.findings(run)} == {"meta.title", "meta.email.subject", "meta.email.to[0]"}

async def test_different_mail_exports_of_same_question_are_held_together(make, conn):
    mail = {"from": "Alex <alex@example.com>", "message_id": "<same@example.com>"}
    table = {name: Parsed("eml", {}, [Segment("p1", "email_body", "Exam answer")], mail, False)
             for name in ("a.eml", "b.eml")}
    pl, bg, *_ = make({"工作/a.eml": "export a", "工作/b.eml": "export b"}, table=table, trial=2)
    run, inv = pl.new_run()
    await pl.confirm(run, select_all(inv))
    await pl.wait_idle()
    assert len(pl._exam.items()) == 1
    assert conn.execute("SELECT status FROM import_files ORDER BY rel_path").fetchall() == [("held_out",)] * 2
    assert bg.calls == []

async def test_parse_failure_counts_only_that_file(make, conn):
    pl, bg, _, _, _ = make({"工作/a.md": "x", "工作/b.md": "y"}, table={"a.md": ParseFailed("timed out")})
    run, inv = pl.new_run(); await pl.confirm(run, select_all(inv)); await pl.wait_idle()
    rows = dict(conn.execute("SELECT rel_path, status FROM import_files WHERE run_id=?", (run,)).fetchall())
    assert rows == {"工作/a.md": "failed", "工作/b.md": "extracted"}

async def test_summary_counts_and_draft_card(make, conn):
    pl, bg, _, cards, drafts = make({"工作/a.md": "x"}, trial=1)
    run, inv = pl.new_run(); await pl.confirm(run, select_all(inv)); await pl.wait_idle()
    await cards.answer(bodies(conn)[-1]["card_id"], "run_all", via="client"); await pl.wait_idle()
    b = bodies(conn)
    assert any(x.get("text_key") == "import.summary_header" or "【" in x.get("text", "") for x in b)
    assert cards.get(b[-1]["card_id"]).kind == "import_summary"
    await cards.answer(b[-1]["card_id"], "draft", via="client"); await pl.wait_idle()
    assert drafts == [run] and state(conn, run) == RunState.REVIEWING

async def test_read_more_adds_sources_without_new_trial(make, conn, home):
    pl, bg, _, cards, _ = make({"工作/a.md": "x"}, trial=1)
    run, inv = pl.new_run(); await pl.confirm(run, select_all(inv)); await pl.wait_idle()
    await cards.answer(bodies(conn)[-1]["card_id"], "run_all", via="client"); await pl.wait_idle()
    await cards.answer(bodies(conn)[-1]["card_id"], "read_more", via="client"); await pl.wait_idle()
    assert state(conn, run) == RunState.INVENTORIED
    (home.import_dir / "笔记").mkdir(); (home.import_dir / "笔记" / "n.md").write_text("z")
    run2, inv2 = pl.new_run()
    assert run2 == run                                       # 同一次导入接着补
    n = len(bg.calls)
    await pl.confirm(run, select_all(inv2)); await pl.wait_idle()
    assert len(bg.calls) == n + 1 and state(conn, run) == RunState.SUMMARY

async def test_names_merged_into_settings(make, settings):
    settings.set("profile.names", ["Alex Chen"])
    pl, *_ = make({"工作/a.md": "x"})
    run, inv = pl.new_run()
    await pl.confirm(run, select_all(inv, names=("Alex", "江")))
    await pl.wait_idle()
    assert settings.get("profile.names") == ["Alex Chen", "Alex", "江"]

async def test_only_one_import_at_a_time(make, conn):
    from megent.distill.pipeline import ImportBusy
    pl, bg, parse, _, _ = make({f"工作/{i}.md": "x" for i in range(5)})
    run, inv = pl.new_run()
    assert pl.new_run()[0] == run                          # 还没确认，重新打开导入页：还是这一条
    await pl.confirm(run, select_all(inv))
    with pytest.raises(ImportBusy):
        await pl.confirm(run, select_all(inv))             # 连点两次"开始"
    with pytest.raises(ImportBusy) as e:
        pl.new_run()                                       # 跑着的时候重新打开导入页
    assert e.value.run_id == run
    await pl.wait_idle()
    assert len(parse.calls) == 5 and len(bg.calls) == 2   # 没有跑两遍
    assert conn.execute("SELECT count(*) FROM import_runs").fetchone()[0] == 1

async def test_stop_after_reopening_page_stops_the_only_import(make, conn):
    from megent.distill.pipeline import ImportBusy
    pl, bg, _, cards, _ = make({f"工作/{i}.md": "x" for i in range(5)})
    run, inv = pl.new_run(); await pl.confirm(run, select_all(inv)); await pl.wait_idle()
    await cards.answer(bodies(conn)[-1]["card_id"], "run_all", via="client")
    with pytest.raises(ImportBusy):
        pl.new_run()
    await pl.cancel(); await pl.wait_idle()
    n = len(bg.calls)
    await asyncio.sleep(0.05)
    assert len(bg.calls) == n and state(conn, run) == RunState.CANCELLED
    assert conn.execute("SELECT count(*) FROM import_runs WHERE state NOT IN ('done', 'cancelled', 'failed')"
                        ).fetchone()[0] == 0
    assert pl.new_run()[0] != run                          # 停了以后可以重新开始

async def test_quarantine_blocks(make, settings):
    pl, *_ = make({"工作/a.md": "x"})
    settings.set("system.quarantine", True)
    with pytest.raises(RuntimeError):
        pl.new_run()

def test_mark_done_moves_reviewing_import_to_done(make, conn):
    """Task 30：ReviewService 的 on_run_done 接 pipeline.mark_done；只动 drafting / reviewing 的那一个。"""
    pl, *_ = make({"a.md": "x"})
    run_id, _ = pl.new_run()
    pl.mark_done(run_id)
    assert state(conn, run_id) == "inventoried"                 # 还没到通读：不动
    conn.execute("UPDATE import_runs SET state='reviewing' WHERE id=?", (run_id,))
    pl.mark_done(run_id)
    assert state(conn, run_id) == "done"
    assert pl.new_run()[0] != run_id                            # 之后可以开新的导入


async def test_monthly_budget_pause_keeps_import_resumable(make, conn, settings, monkeypatch):
    from megent.models.gateway import ModelUnavailable

    pl, bg, _, _, _ = make({f"工作/{i}.md": "x" for i in range(4)})
    real_complete = bg.complete_json
    hit_budget = asyncio.Event()
    resume = asyncio.Event()

    async def complete(*args, **kwargs):
        if not hit_budget.is_set():
            settings.set("system.paused_all", {
                "by": "system", "reason": "budget_exhausted", "at": "2026-11-01T00:00:00Z",
            })
            hit_budget.set()
            raise ModelUnavailable(cause="budget", text_key="task.system_paused.budget", params={})
        return await real_complete(*args, **kwargs)

    real_sleep = asyncio.sleep
    async def sleep(delay):
        if delay == 5:
            await resume.wait()
        else:
            await real_sleep(delay)

    monkeypatch.setattr(bg, "complete_json", complete)
    monkeypatch.setattr("megent.distill.pipeline.asyncio.sleep", sleep)
    run, inv = pl.new_run()
    await pl.confirm(run, select_all(inv))
    try:
        await asyncio.wait_for(hit_budget.wait(), 2)
        assert state(conn, run) == RunState.TRIAL
        assert bg.calls == []
    finally:
        settings.set("system.paused_all", None)
        resume.set()
    await asyncio.wait_for(pl.wait_idle(), 2)
    assert state(conn, run) == RunState.TRIAL_DONE
    assert len(bg.calls) == 2


async def test_picked_folder_is_read_in_place(make, conn, settings, tmp_path_factory):
    """导入页加的文件夹：原地读（不拷进导入目录），材料记 @picked/ 路径，原件不动。"""
    outside = tmp_path_factory.mktemp("mine") / "报告"
    outside.mkdir()
    (outside / "季度总结.md").write_text("我的季度总结")
    settings.set("import.folders", [str(outside)])
    pl, _, parse, _, _ = make({})
    run, inv = pl.new_run()
    src = [s for s in inv.sources if s.kind == "picked"]
    assert len(src) == 1 and src[0].default_selected
    await pl.confirm(run, Selection(selected=[src[0].no], mine=[src[0].no], drawers={}, names=["Alex"],
                                    extra_excludes=[]))
    await pl.wait_idle()
    assert parse.calls == ["季度总结.md"]
    rel = conn.execute("SELECT rel_path FROM materials").fetchone()[0]
    assert rel.startswith("@picked/") and rel.endswith("/季度总结.md")
    assert (outside / "季度总结.md").read_text() == "我的季度总结"
    conn.execute("INSERT INTO secret_findings (run_id, rel_path, loc, kind, at) VALUES (?,?,?,?,?)",
                 (run, rel, "p1", "secret", "now"))
    assert pl.findings(run)[0]["rel_path"] == str(outside / "季度总结.md")
